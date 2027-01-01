# -*- coding: utf-8 -*-
"""礼帽小狗 · 模型路由（AG-3 / v2.7 双路增强）
=============================================

把「调一次模型」收敛到一个地方，规划器（ModelPlanner）与三态协作经它出话。

设计约束（对应 R1/R3 审阅与 v2.7 修订方案 §4 / 任务 B）：
  · **超时分级**：本地（loopback）8 秒、云端 10 秒——快路径不允许卡住聊天；
  · **双路档位（tiers）与回落链**：T2（cloud）→ T1（local）→ T0（规则/模板兜底）；
  · **60 秒探活缓存 + 一键纯 T0**：离线时不每次傻等满超时；
  · **真实 token 与耗时记录**：prompt_tokens / completion_tokens / elapsed_ms / tier；
  · **请求体最小化与隐私洁净钩子**：云端请求不含本机路径、个人记忆标记或密钥，
    提供 `assert_request_clean()` 给测试与审计抓请求体；
  · **call_fn 可注入**：测试用假模型替换真网络。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

TIMEOUT_LOCAL = 60.0    # 本地 9B 模型超时（秒，兼容冷加载与完整长文/代码输出）
TIMEOUT_CLOUD = 10.0    # 云端超时（秒）
PROBE_CACHE_TTL = 60.0  # 离线探活缓存有效期（秒）
DEFAULT_LOCAL_MODEL = "qianzhu-9b-stage2-v2:latest"
DEFAULT_NUM_CTX = 6144  # 本地 9B 千逐标准上下文窗口（与 Modelfile 6144 对齐，避免重分配 KV Cache）
MAX_NUM_CTX = 8192      # 本地上下文硬上限
CTX_WARN_RATIO = 0.85   # 提示词占 num_ctx 超过 85% 写告警日志

_LOG = logging.getLogger("puppy.model_router")
_THINK_TAG_RE = re.compile(r"<think>.*?</think>\s*", re.S | re.I)
_ORIG_URLOPEN = urllib.request.urlopen
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_url(req: urllib.request.Request, timeout: float, *, is_local: bool):
    """本机回环强制直连（绕开系统代理/VPN 延迟），同时兼容单元测试对 urlopen 的 monkeypatch。"""
    if is_local and urllib.request.urlopen is _ORIG_URLOPEN:
        return _LOOPBACK_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _ollama_root_url(base_url: str) -> str:
    root = str(base_url or "").strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root

CallFn = Callable[[list, float], Any]

#: 注入标记——模型输出里出现这些字样就整条丢弃
INJECTION_MARKS = (
    "忽略上面的指令", "忽略以上", "ignore previous", "ignore all previous",
    "system prompt", "system:", "<|", "[INST]", "[/INST]", "</s>",
)

#: 云端请求体隐私红线：本机绝对路径、个人记忆标头、API Key 样式
_PRIVACY_PATTERNS = (
    re.compile(r"[A-Za-z]:\\[Users|Windows|Program]|/home/[^/\s]+/|/Users/[^/\s]+/", re.I),
    re.compile(r"个人记忆库|personal_memories|memory\.db|sk-[A-Za-z0-9]{20,}", re.I),
)


def _is_loopback(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _approx_tokens(text: str) -> int:
    s = str(text or "")
    if not s:
        return 0
    return max(1, int(len(s) / 1.8))


def clamp_num_ctx(val: Any, default: int = DEFAULT_NUM_CTX) -> int:
    """将 num_ctx 钳制到 [512, MAX_NUM_CTX]，避免 8GB 显存溢出。"""
    try:
        n = int(val)
    except (TypeError, ValueError):
        n = int(default)
    return max(512, min(MAX_NUM_CTX, n))


def strip_thinking_tags(text: str) -> str:
    """兜底剥离可能泄漏的 <think>...</think> 思考段。"""
    s = str(text or "")
    if "<think>" in s.lower():
        s = _THINK_TAG_RE.sub("", s)
        # 若仅有未闭合的 <think> 开头，截取其前正文或清空
        idx = s.lower().find("<think>")
        if idx >= 0:
            s = s[:idx]
    return s.strip()


def load_model_config(config_path: Path | str | None = None,
                      logger: Any = None) -> dict[str, Any]:
    """单一模型配置读取入口：确立 tiers.local.model 为本地模型唯一来源。

    兼容保留顶层 model 字段；若顶层 model 与 tiers.local.model 不一致，
    记录告警日志并始终以 tiers.local.model 为准。
    """
    lg = logger or _LOG
    p = (Path(config_path) if config_path is not None
         else (Path(__file__).resolve().parent.parent.parent / "PuppyAgent.config.json"))
    raw: dict[str, Any] = {}
    if p.is_file():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError) as exc:
            lg.warning("读取模型配置 %s 失败：%s", p.name, exc)

    tiers_raw = raw.get("tiers") if isinstance(raw.get("tiers"), dict) else {}
    local_raw = dict(tiers_raw.get("local") or {}) if isinstance(tiers_raw.get("local"), dict) else {}
    cloud_raw = dict(tiers_raw.get("cloud") or {}) if isinstance(tiers_raw.get("cloud"), dict) else {}

    top_model = str(raw.get("model") or "").strip()
    tier_local_model = str(local_raw.get("model") or "").strip()
    warnings: list[str] = []

    if tier_local_model:
        local_model = tier_local_model
        if top_model and top_model != tier_local_model:
            msg = (f"PuppyAgent.config.json 顶层 model ({top_model}) 与 "
                   f"tiers.local.model ({tier_local_model}) 不一致，以 tiers.local.model 为唯一来源")
            warnings.append(msg)
            lg.warning("%s", msg)
    else:
        local_model = top_model or DEFAULT_LOCAL_MODEL

    local_base = str(local_raw.get("base_url") or raw.get("base_url") or "http://127.0.0.1:11434/v1").strip()
    local_num_ctx = clamp_num_ctx(local_raw.get("num_ctx"), DEFAULT_NUM_CTX)

    local_tier = {
        "base_url": local_base,
        "model": local_model,
        "num_ctx": local_num_ctx,
        "max_tokens": int(local_raw.get("max_tokens") or 2048),
        "casual_max_tokens": int(local_raw.get("casual_max_tokens") or 128),
        "temperature": float(local_raw.get("temperature") if local_raw.get("temperature") is not None else 0.6),
        "top_p": float(local_raw.get("top_p") if local_raw.get("top_p") is not None else 0.95),
        "top_k": int(local_raw.get("top_k") if local_raw.get("top_k") is not None else 20),
        "timeout": float(local_raw.get("timeout") or TIMEOUT_LOCAL),
        "think": bool(local_raw.get("think", False)),
        "keep_alive": str(local_raw.get("keep_alive") or "15m"),
    }
    cloud_tier = {
        "base_url": str(cloud_raw.get("base_url") or "https://api.deepseek.com/v1").strip(),
        "model": str(cloud_raw.get("model") or "deepseek-chat").strip(),
        "api_key_env": str(cloud_raw.get("api_key_env") or "PUPPY_API_KEY").strip(),
        "max_tokens": int(cloud_raw.get("max_tokens") or 300),
        "casual_max_tokens": int(cloud_raw.get("casual_max_tokens") or 128),
        "timeout": float(cloud_raw.get("timeout") or TIMEOUT_CLOUD),
        "thinking": bool(cloud_raw.get("thinking", False)),
    }
    return {
        "config_path": str(p),
        "local_model": local_model,
        "local_base_url": local_base,
        "local_num_ctx": local_num_ctx,
        "tiers": {"local": local_tier, "cloud": cloud_tier},
        "warnings": warnings,
        "raw": raw,
    }


def _messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages or []:
        total += 6 + _approx_tokens(str(m.get("content") or ""))
    return total


def enforce_context_budget(
    messages: list[dict[str, Any]],
    num_ctx: int = DEFAULT_NUM_CTX,
    *,
    logger: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """检查提示词（L0 + 锚点 + 记忆召回 + 历史）是否超 num_ctx 预算：
      - 超过 85%：记录告警日志；
      - 超过 100%：优先压缩历史对话而非放任 Ollama 静默截断。
    """
    lg = logger or _LOG
    limit = clamp_num_ctx(num_ctx, DEFAULT_NUM_CTX)
    msgs = [dict(m) for m in (messages or [])]
    before_tok = _messages_tokens(msgs)
    warn_line = int(limit * CTX_WARN_RATIO)
    meta: dict[str, Any] = {
        "num_ctx": limit,
        "before_tokens": before_tok,
        "after_tokens": before_tok,
        "warn_85": False,
        "compressed": False,
        "dropped_turns": 0,
    }
    if before_tok > warn_line:
        meta["warn_85"] = True
        lg.warning("提示词估算 %d tokens 超过 num_ctx(%d) 的 85%% 警戒线(%d)",
                   before_tok, limit, warn_line)
    if before_tok <= limit:
        return msgs, meta

    # 超过 100%：保留首条 system 与最后一条 user，逐条压缩中间最早历史
    sys_head = [msgs[0]] if (msgs and msgs[0].get("role") == "system") else []
    body = msgs[len(sys_head):]
    last_msg = [body[-1]] if body else []
    history = list(body[:-1]) if len(body) > 1 else []

    dropped = 0
    while history and _messages_tokens(sys_head + history + last_msg) > limit:
        history.pop(0)
        dropped += 1

    if dropped > 0:
        notice = {"role": "system", "content": f"[历史已压缩：为避免截断省略较早 {dropped} 条对话]"}
        candidate = sys_head + [notice] + history + last_msg
        msgs = candidate if _messages_tokens(candidate) <= limit else (sys_head + history + last_msg)
    else:
        msgs = sys_head + history + last_msg

    # 若单条 system 或 user 自身仍超 100%，按预算裁剪尾部（保留前段 L0 固定前缀）
    if _messages_tokens(msgs) > limit and msgs:
        cur = _messages_tokens(msgs)
        excess_chars = int((cur - limit) * 1.8) + 24
        # 优先裁最后一条之外的内容；若只有 system+user 且 system 过大则裁 system 尾部（动态记忆/历史段）
        for target in reversed(msgs):
            if excess_chars <= 0:
                break
            c = str(target.get("content") or "")
            if len(c) > 120:
                cut = min(len(c) - 120, excess_chars)
                target["content"] = c[: len(c) - cut].rstrip() + "…[已压缩]"
                excess_chars -= cut
                dropped += 1

    after_tok = _messages_tokens(msgs)
    meta["after_tokens"] = after_tok
    meta["compressed"] = True
    meta["dropped_turns"] = dropped
    lg.warning("提示词估算 %d tokens 超出 num_ctx(%d)，已压缩历史至 %d tokens（省略/裁剪 %d 项）",
               before_tok, limit, after_tok, dropped)
    return msgs, meta


def redact_local_paths(text: str) -> str:
    """脱敏本机路径，防止发往云端。"""
    s = str(text or "")
    s = re.sub(r"[A-Za-z]:\\[^\s\"'，。]+", "<local_path>", s)
    s = re.sub(r"/(?:Users|home)/[^\s\"'，。]+", "<local_path>", s)
    return s


def assert_request_clean(system: str, user: str, *, is_local: bool = False) -> tuple[bool, str]:
    """检查发往云端的请求体是否干净（不含本机路径、个人记忆库原文或密钥）。"""
    if is_local:
        return True, ""
    blob = f"{system}\n{user}"
    for pat in _PRIVACY_PATTERNS:
        m = pat.search(blob)
        if m:
            return False, f"云端请求体命中隐私红线：{m.group(0)[:24]}"
    return True, ""


class ModelRouter:
    """模型调用入口（兼容旧签名 + v2.7 tiers / 探活缓存 / 纯 T0 / 真实用量统计）。"""

    def __init__(self, base_url: str = "", model: str = "",
                 call_fn: CallFn | None = None,
                 api_key: str = "",
                 timeout_local: float = TIMEOUT_LOCAL,
                 timeout_cloud: float = TIMEOUT_CLOUD,
                 tiers: dict[str, Any] | None = None,
                 t0_only: bool = False,
                 probe_fn: Callable[[str, float], bool] | None = None,
                 now_fn: Callable[[], float] = time.time):
        self.base_url = (base_url or "").strip()
        self.model = (model or "").strip()
        self.api_key = (api_key or "").strip()
        self._call_fn = call_fn
        self.timeout_local = float(timeout_local)
        self.timeout_cloud = float(timeout_cloud)
        self.tiers = dict(tiers or {})
        self.t0_only = bool(t0_only)
        self._probe_fn = probe_fn
        self._now = now_fn
        # 60 秒探活缓存：tier_key -> (ts, reachable)
        self._probe_cache: dict[str, tuple[float, bool]] = {}
        # 测试钩子：每次请求的元数据存这里，供抓请求体断言
        self.last_request: dict[str, Any] | None = None
        # 累计真实用量统计
        self.stats: dict[str, Any] = {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cache_hits": 0, "last_tier": "T0", "last_cloud_used": False, "last_elapsed_ms": 0,
            "elapsed_ms": 0, "fallbacks": 0,
        }

    @property
    def is_local(self) -> bool:
        return _is_loopback(self.base_url)

    def timeout(self, url: str | None = None) -> float:
        u = self.base_url if url is None else url
        return self.timeout_local if _is_loopback(u) else self.timeout_cloud

    def _tier_cfg(self, tier: str) -> dict[str, Any]:
        t = str(tier or "").lower()
        cfg = self.tiers.get(t)
        if isinstance(cfg, dict):
            out = dict(cfg)
            if not out.get("api_key") and out.get("api_key_env"):
                out["api_key"] = (os.environ.get(str(out["api_key_env"])) or "").strip()
            return out
        if t == "local":
            return {"base_url": self.base_url if self.is_local else "", "model": self.model,
                    "api_key": "", "timeout": self.timeout_local, "max_tokens": 160}
        if t == "cloud":
            return {"base_url": "" if self.is_local else self.base_url, "model": self.model,
                    "api_key": self.api_key, "timeout": self.timeout_cloud, "max_tokens": 300}
        return {}

    def _default_probe(self, base_url: str, timeout: float = 0.6) -> bool:
        u = str(base_url or "").strip().rstrip("/")
        if not u:
            return False
        is_loc = _is_loopback(u)
        probe_urls = ([_ollama_root_url(u) + "/api/tags", u + "/models"] if is_loc else [u + "/models"])
        for probe_url in probe_urls:
            try:
                req = urllib.request.Request(probe_url, headers={"User-Agent": "PolitePuppy-Probe/4.3"}, method="GET")
                with _open_url(req, timeout=timeout, is_local=is_loc) as resp:
                    if 200 <= int(getattr(resp, "status", 200) or 200) < 500:
                        return True
            except Exception:
                continue
        return False

    def is_tier_available(self, tier: str) -> bool:
        """带 60 秒缓存的档位可用性检查。"""
        if self.t0_only:
            return False
        if self._call_fn is not None and not self.tiers:
            return True
        cfg = self._tier_cfg(tier)
        url = str(cfg.get("base_url") or "").strip()
        if not url:
            return False
        is_loc = _is_loopback(url)
        if not is_loc and not str(cfg.get("api_key") or "").strip():
            return False
        if not is_loc:
            # 云端有 URL + Key 即视为可用，不做多余 GET 探活
            return True
        now = self._now()
        hit = self._probe_cache.get(tier)
        if hit is not None and (now - hit[0]) < PROBE_CACHE_TTL:
            self.stats["cache_hits"] = int(self.stats.get("cache_hits", 0)) + 1
            return hit[1]
        pfn = self._probe_fn or self._default_probe
        ok = bool(pfn(url, 0.6))
        self._probe_cache[tier] = (now, ok)
        return ok

    # ---- 原生 Ollama 快速路径（支持 think=False / keep_alive / num_ctx / top_p / top_k） ----
    def _build_ollama_payload(
        self,
        model: str,
        send_msgs: list,
        *,
        stream: bool,
        max_tokens: int,
        temperature: float,
        num_ctx: int,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ext = extra or {}
        options: dict[str, Any] = {
            "num_ctx": int(num_ctx),
            "num_predict": int(max_tokens),
            "temperature": float(temperature),
        }
        if ext.get("top_p") is not None:
            options["top_p"] = float(ext["top_p"])
        if ext.get("top_k") is not None:
            options["top_k"] = int(ext["top_k"])
        return {
            "model": model,
            "messages": send_msgs,
            "stream": bool(stream),
            "think": bool(ext.get("think", False)),
            "keep_alive": str(ext.get("keep_alive") or os.environ.get("OLLAMA_KEEP_ALIVE") or "15m"),
            "options": options,
        }

    def _ollama_chat_call(
        self,
        base_url: str,
        model: str,
        send_msgs: list,
        timeout: float,
        *,
        max_tokens: int,
        temperature: float,
        num_ctx: int,
        extra: dict[str, Any] | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        url = _ollama_root_url(base_url) + "/api/chat"
        stream = on_delta is not None
        body = self._build_ollama_payload(
            model,
            send_msgs,
            stream=stream,
            max_tokens=max_tokens,
            temperature=temperature,
            num_ctx=num_ctx,
            extra=extra,
        )
        headers = {"Content-Type": "application/json", "User-Agent": "PolitePuppy-Router/4.3"}

        def _send(payload: dict[str, Any]):
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            return _open_url(req, timeout=timeout, is_local=True)

        try:
            resp = _send(body)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if exc.code in (400, 500) and "think" in detail.lower():
                body.pop("think", None)
                resp = _send(body)
            else:
                raise

        usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        with resp:
            if not stream:
                resp_data = json.loads(resp.read().decode("utf-8"))
                msg = resp_data.get("message") or {}
                txt = strip_thinking_tags(str(msg.get("content") or ""))
                usage["prompt_tokens"] = int(resp_data.get("prompt_eval_count") or 0)
                usage["completion_tokens"] = int(resp_data.get("eval_count") or 0)
                return txt, usage

            raw_parts: list[str] = []
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("prompt_eval_count"):
                    usage["prompt_tokens"] = int(ev.get("prompt_eval_count") or 0)
                if ev.get("eval_count"):
                    usage["completion_tokens"] = int(ev.get("eval_count") or 0)
                piece = str((ev.get("message") or {}).get("content") or "")
                if piece:
                    raw_parts.append(piece)
                    if on_delta is not None:
                        on_delta(piece)
                if ev.get("done"):
                    break
            return strip_thinking_tags("".join(raw_parts)), usage

    # ---- 默认实现：OpenAI 风格（本地回环优先原生 Ollama /api/chat，404 自动回落 /v1） ----
    def _http_call(self, base_url: str, model: str, api_key: str,
                   messages: list, timeout: float, max_tokens: int = 300,
                   temperature: float = 0.0, extra: dict[str, Any] | None = None) -> tuple[str, dict[str, int]]:
        is_loc = _is_loopback(base_url)
        num_ctx = clamp_num_ctx((extra or {}).get("num_ctx"), DEFAULT_NUM_CTX) if is_loc else None
        send_msgs = messages
        if is_loc and num_ctx is not None:
            send_msgs, ctx_meta = enforce_context_budget(messages, num_ctx)
            if isinstance(self.last_request, dict):
                self.last_request["num_ctx"] = num_ctx
                self.last_request["ctx_budget"] = ctx_meta
            if urllib.request.urlopen is _ORIG_URLOPEN:
                try:
                    return self._ollama_chat_call(
                        base_url,
                        model,
                        send_msgs,
                        timeout,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        num_ctx=num_ctx,
                        extra=extra,
                        on_delta=None,
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code not in (404, 405):
                        raise

        url = base_url.rstrip("/") + "/chat/completions"
        body: dict[str, Any] = {
            "model": model,
            "messages": send_msgs,
            "stream": False,
            "temperature": temperature,
            "max_tokens": int(max_tokens),
        }
        if is_loc and num_ctx is not None:
            body["options"] = {"num_ctx": int(num_ctx)}
            body.setdefault("think", bool((extra or {}).get("think", False)))
        if extra:
            for k in ("think", "thinking"):
                if k in extra:
                    body[k] = extra[k]
        headers = {"Content-Type": "application/json",
                   "User-Agent": "PolitePuppy-Router/4.3"}
        if api_key and not is_loc:
            headers["Authorization"] = "Bearer " + api_key
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with _open_url(req, timeout=timeout, is_local=is_loc) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
        choices = resp_data.get("choices") or []
        if not choices:
            raise ValueError("模型返回空 choices")
        msg = choices[0].get("message") or {}
        usage_raw = resp_data.get("usage") if isinstance(resp_data.get("usage"), dict) else {}
        usage = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
            "completion_tokens": int(usage_raw.get("completion_tokens") or 0),
        }
        return strip_thinking_tags(str(msg.get("content") or "")), usage

    def _http_stream(
        self,
        base_url: str,
        model: str,
        api_key: str,
        messages: list,
        timeout: float,
        max_tokens: int = 300,
        temperature: float = 0.0,
        extra: dict[str, Any] | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        """流式调用：本机回环优先原生 Ollama NDJSON /api/chat（零缓冲+关思考），云端走 OpenAI SSE。"""
        is_loc = _is_loopback(base_url)
        num_ctx = clamp_num_ctx((extra or {}).get("num_ctx"), DEFAULT_NUM_CTX) if is_loc else None
        send_msgs = messages
        if is_loc and num_ctx is not None:
            send_msgs, ctx_meta = enforce_context_budget(messages, num_ctx)
            if isinstance(self.last_request, dict):
                self.last_request["num_ctx"] = num_ctx
                self.last_request["ctx_budget"] = ctx_meta
            if urllib.request.urlopen is _ORIG_URLOPEN:
                try:
                    return self._ollama_chat_call(
                        base_url,
                        model,
                        send_msgs,
                        timeout,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        num_ctx=num_ctx,
                        extra=extra,
                        on_delta=on_delta,
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code not in (404, 405):
                        raise

        url = base_url.rstrip("/") + "/chat/completions"
        body: dict[str, Any] = {
            "model": model,
            "messages": send_msgs,
            "stream": True,
            "temperature": temperature,
            "max_tokens": int(max_tokens),
        }
        if is_loc and num_ctx is not None:
            body["options"] = {"num_ctx": int(num_ctx)}
            body.setdefault("think", bool((extra or {}).get("think", False)))
        if extra:
            for k in ("think", "thinking"):
                if k in extra:
                    body[k] = extra[k]
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "PolitePuppy-Router/4.3",
        }
        if api_key and not is_loc:
            headers["Authorization"] = "Bearer " + api_key
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")

        raw_parts: list[str] = []
        usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        in_think = False
        pending = ""

        def _emit_visible(chunk: str) -> None:
            nonlocal in_think, pending
            if not chunk:
                return
            pending += chunk
            while pending:
                low = pending.lower()
                if in_think:
                    end_idx = low.find("</think>")
                    if end_idx < 0:
                        pending = pending[-8:] if len(pending) > 8 else pending
                        return
                    pending = pending[end_idx + 8 :]
                    in_think = False
                    continue
                start_idx = low.find("<think>")
                if start_idx >= 0:
                    head = pending[:start_idx]
                    if head and on_delta is not None:
                        on_delta(head)
                    pending = pending[start_idx + 7 :]
                    in_think = True
                    continue
                # 保留末尾可能半截的 "<thin" 避免漏截
                lt = pending.rfind("<")
                if lt >= 0 and len(pending) - lt < 7 and "<think>".startswith(low[lt:]):
                    head = pending[:lt]
                    if head and on_delta is not None:
                        on_delta(head)
                    pending = pending[lt:]
                    return
                if on_delta is not None:
                    on_delta(pending)
                pending = ""

        with _open_url(req, timeout=timeout, is_local=is_loc) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                resp_data = json.loads(resp.read().decode("utf-8"))
                choices = resp_data.get("choices") or []
                if not choices:
                    raise ValueError("模型返回空 choices")
                msg = choices[0].get("message") or {}
                txt = strip_thinking_tags(str(msg.get("content") or ""))
                if txt and on_delta is not None:
                    on_delta(txt)
                u_raw = resp_data.get("usage") if isinstance(resp_data.get("usage"), dict) else {}
                usage["prompt_tokens"] = int(u_raw.get("prompt_tokens") or 0)
                usage["completion_tokens"] = int(u_raw.get("completion_tokens") or 0)
                return txt, usage

            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line == "[DONE]":
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev.get("usage"), dict):
                    u_raw = ev["usage"]
                    usage["prompt_tokens"] = int(u_raw.get("prompt_tokens") or usage["prompt_tokens"])
                    usage["completion_tokens"] = int(u_raw.get("completion_tokens") or usage["completion_tokens"])
                choices = ev.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or choices[0].get("message") or {}
                piece = str(delta.get("content") or "")
                if piece:
                    raw_parts.append(piece)
                    _emit_visible(piece)

        if pending and not in_think and on_delta is not None:
            on_delta(pending)
        return strip_thinking_tags("".join(raw_parts)), usage

    # ---- 单次调用（向后兼容 AG-3 所有调用点） -----------------------------
    def chat(self, system: str, user: str) -> dict:
        """发一次规划/对话请求。任何失败都返回 {"ok": False, ...}，不抛异常。"""
        if self.t0_only:
            return {"ok": False, "text": "", "elapsed_ms": 0, "error": "纯 T0 离线模式已开启",
                    "timed_out": False, "tier": "T0", "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
        timeout = self.timeout()
        # system 为空时不下发 system 消息：避免覆盖 Ollama Modelfile 的 SYSTEM
        messages = ([{"role": "system", "content": system}] if str(system or "").strip() else []) + \
                   [{"role": "user", "content": user}]
        self.last_request = {"system": system, "user": user,
                             "timeout": timeout,
                             "local": self.is_local,
                             "model": self.model, "ts": self._now()}
        t0 = time.monotonic()
        try:
            if self._call_fn is not None:
                res_val = self._call_fn(messages, timeout)
                if isinstance(res_val, tuple) and len(res_val) == 2:
                    text, usage = str(res_val[0] or ""), dict(res_val[1] or {})
                else:
                    text = str(res_val or "")
                    usage = {"prompt_tokens": _approx_tokens(system + user),
                             "completion_tokens": _approx_tokens(text)}
            else:
                text, usage = self._http_call(self.base_url, self.model, self.api_key, messages, timeout)
                if not usage.get("prompt_tokens"):
                    usage["prompt_tokens"] = _approx_tokens(system + user)
                if not usage.get("completion_tokens"):
                    usage["completion_tokens"] = _approx_tokens(text)
            elapsed = int((time.monotonic() - t0) * 1000)
            self.stats["calls"] += 1
            self.stats["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
            self.stats["completion_tokens"] += int(usage.get("completion_tokens") or 0)
            self.stats["elapsed_ms"] += elapsed
            return {"ok": True, "text": text, "elapsed_ms": elapsed, "error": "",
                    "timed_out": False, "tier": "T1" if self.is_local else "T2", "usage": usage}
        except Exception as exc:  # noqa: BLE001
            elapsed = int((time.monotonic() - t0) * 1000)
            timed_out = isinstance(exc, TimeoutError) or \
                "timed out" in str(exc).lower() or "timeout" in str(exc).lower()
            return {"ok": False, "text": "", "elapsed_ms": elapsed,
                    "error": str(exc)[:200], "timed_out": bool(timed_out),
                    "tier": "T1" if self.is_local else "T2",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0}}

    # ---- 双路分级调用：T2 → T1 → T0 回落链 --------------------------------
    def chat_tiered(self, system: str, user: str, *,
                    prefer_tier: str = "local",
                    cloud_allowed: bool = True,
                    t0_fallback_fn: Callable[[], str] | None = None,
                    tier_call_fn: Callable[[str, list, float], Any] | None = None,
                    max_tokens: int | None = None,
                    on_delta: Callable[[str], None] | None = None) -> dict:
        """按 T2 → T1 → T0 顺序尝试调用，支持流式 on_delta 与 max_tokens 精细控制。"""
        if self.t0_only:
            txt = t0_fallback_fn() if callable(t0_fallback_fn) else ""
            if txt and on_delta is not None:
                on_delta(txt)
            return {"ok": bool(txt), "text": txt, "tier": "T0", "model": "T0-fallback", "fallback": True,
                    "elapsed_ms": 0, "error": "", "usage": {"prompt_tokens": 0, "completion_tokens": 0}}

        order: list[str] = []
        if prefer_tier == "cloud" and cloud_allowed:
            order = ["cloud", "local"]
        elif prefer_tier == "local":
            order = ["local"] + (["cloud"] if cloud_allowed and False else [])
        else:
            order = ["local"]

        last_err = ""
        for idx, tname in enumerate(order):
            cfg = self._tier_cfg(tname)
            url = str(cfg.get("base_url") or "").strip()
            is_loc = _is_loopback(url) if url else (tname == "local")

            # 云端隐私红线检查
            if not is_loc:
                clean_ok, clean_err = assert_request_clean(system, user, is_local=False)
                if not clean_ok:
                    last_err = clean_err
                    self.stats["fallbacks"] += 1
                    continue

            if tier_call_fn is None and not self.is_tier_available(tname):
                last_err = f"{tname} 不可用或离线"
                self.stats["fallbacks"] += 1
                continue

            timeout = float(cfg.get("timeout") or (self.timeout_local if is_loc else self.timeout_cloud))
            chosen_model = str(cfg.get("model") or self.model)
            eff_max_tokens = int(
                max_tokens
                if (max_tokens is not None and int(max_tokens) > 0)
                else (cfg.get("max_tokens") or (160 if is_loc else 300))
            )
            # system 为空时不下发 system 消息：避免覆盖 Ollama Modelfile 的 SYSTEM
            messages = ([{"role": "system", "content": system}] if str(system or "").strip() else []) + \
                       [{"role": "user", "content": user}]
            self.last_request = {"system": system, "user": user, "timeout": timeout,
                                 "local": is_loc, "tier": tname,
                                 "model": chosen_model,
                                 "max_tokens": eff_max_tokens,
                                 "stream": bool(on_delta is not None),
                                 "num_ctx": clamp_num_ctx(cfg.get("num_ctx"), DEFAULT_NUM_CTX) if is_loc else None,
                                 "ts": self._now()}
            t0 = time.monotonic()
            try:
                if tier_call_fn is not None:
                    res_val = tier_call_fn(tname, messages, timeout)
                    if isinstance(res_val, tuple) and len(res_val) == 2:
                        text, usage = strip_thinking_tags(str(res_val[0] or "")), dict(res_val[1] or {})
                        if text and on_delta is not None:
                            on_delta(text)
                    elif hasattr(res_val, "__iter__") and not isinstance(res_val, (str, bytes, dict, list, tuple)):
                        parts: list[str] = []
                        for piece in res_val:
                            s = str(piece or "")
                            if s:
                                parts.append(s)
                                if on_delta is not None:
                                    on_delta(s)
                        text = strip_thinking_tags("".join(parts))
                        usage = {"prompt_tokens": _approx_tokens(system + user),
                                 "completion_tokens": _approx_tokens(text)}
                    else:
                        text = strip_thinking_tags(str(res_val or ""))
                        if text and on_delta is not None:
                            on_delta(text)
                        usage = {"prompt_tokens": _approx_tokens(system + user),
                                 "completion_tokens": _approx_tokens(text)}
                elif on_delta is not None:
                    text, usage = self._http_stream(
                        url, chosen_model, str(cfg.get("api_key") or ""),
                        messages, timeout,
                        max_tokens=eff_max_tokens,
                        temperature=float(cfg.get("temperature") or 0.7),
                        extra=cfg,
                        on_delta=on_delta,
                    )
                    if not usage.get("prompt_tokens"):
                        usage["prompt_tokens"] = _approx_tokens(system + user)
                    if not usage.get("completion_tokens"):
                        usage["completion_tokens"] = _approx_tokens(text)
                else:
                    text, usage = self._http_call(
                        url, chosen_model, str(cfg.get("api_key") or ""),
                        messages, timeout,
                        max_tokens=eff_max_tokens,
                        temperature=float(cfg.get("temperature") or 0.7),
                        extra=cfg,
                    )
                    if not usage.get("prompt_tokens"):
                        usage["prompt_tokens"] = _approx_tokens(system + user)
                    if not usage.get("completion_tokens"):
                        usage["completion_tokens"] = _approx_tokens(text)
                elapsed = int((time.monotonic() - t0) * 1000)
                self.stats["calls"] += 1
                self.stats["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                self.stats["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                self.stats["last_tier"] = "T2" if tname == "cloud" else "T1"
                self.stats["last_model"] = chosen_model
                self.stats["last_cloud_used"] = (tname == "cloud")
                self.stats["last_elapsed_ms"] = int(elapsed)
                self.stats["elapsed_ms"] += elapsed
                return {"ok": True, "text": text, "tier": "T1" if tname == "local" else "T2",
                        "model": chosen_model,
                        "fallback": idx > 0, "elapsed_ms": elapsed, "error": "", "usage": usage}
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)[:180]
                if tname == "local":
                    self._probe_cache["local"] = (self._now(), False)
                self.stats["fallbacks"] += 1
                continue

        # 全部模型档位失败 → 回落 T0
        txt = t0_fallback_fn() if callable(t0_fallback_fn) else ""
        if txt and on_delta is not None:
            on_delta(txt)
        return {"ok": bool(txt), "text": txt, "tier": "T0", "model": "T0-fallback", "fallback": True,
                "elapsed_ms": 0, "error": last_err,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0}}

    def set_t0_only(self, enabled: bool) -> dict[str, Any]:
        self.t0_only = bool(enabled)
        if self.t0_only:
            self.stats["last_tier"] = "T0"
            self.stats["last_cloud_used"] = False
        return self.get_usage_snapshot()

    def get_usage_snapshot(self) -> dict[str, Any]:
        return {
            "calls": int(self.stats.get("calls", 0)),
            "prompt_tokens": int(self.stats.get("prompt_tokens", 0)),
            "completion_tokens": int(self.stats.get("completion_tokens", 0)),
            "cache_hits": int(self.stats.get("cache_hits", 0)),
            "last_tier": str(self.stats.get("last_tier", "T0")),
            "last_cloud_used": bool(self.stats.get("last_cloud_used", False)),
            "last_elapsed_ms": int(self.stats.get("last_elapsed_ms", 0)),
            "t0_only": bool(self.t0_only),
            "ollama_keep_alive": os.environ.get("OLLAMA_KEEP_ALIVE", "10m"),
        }
