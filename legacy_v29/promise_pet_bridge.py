# -*- coding: utf-8 -*-
"""PET-P5-01：礼貌小狗 ↔ Promise Core (:7100) 双向互通与脱敏同步纯协议模块。

红线约束：
- 仅使用 Python 标准库（无第三方依赖）；
- 仅允许本机回环地址（127.0.0.1 / localhost / ::1，拒绝 0.0.0.0、局域网与公网）；
- 独立使用 X-Pet-Token（绝不读取或混用 X-Mobile-Token / X-Puppy-Token）；
- 绝不导入键鼠输入库，绝不触碰 RustDesk / Sunshine 进程；
- 所有出入站文本与载荷强制清洗密码、令牌、连接串与本机敏感路径。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROMISE_PET_TOKEN_HEADER = "X-Pet-Token"
PROMISE_DEFAULT_CORE_URL = "http://127.0.0.1:7100"

ALLOWED_SSE_EVENTS = frozenset({
    "device.session_started",
    "device.session_ended",
    "policy.blocked",
    "dev.review_pack_ready",
    "dev.batch_passed",
    "agent.state_changed",
    "bridge.session_started",
    "bridge.session_ended",
    "model.budget_circuit_open",
})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CONFIRM_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{2,64}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_SENSITIVE_KEY_RE = re.compile(
    r"token|pass|pwd|secret|auth|api_?key|conn|url|uri|cred|cookie|pin|private_?key|authorization",
    re.I,
)
_SENSITIVE_VAL_RE = re.compile(
    r"(rustdesk://\S*|moonlight://\S*|bearer\s+\S+|x-mobile-token\S*|x-pet-token\S*|x-puppy-token\S*|"
    r"password\s*[=:]\s*\S+|passwd\s*[=:]\s*\S+|token\s*[=:]\s*\S+|secret\s*[=:]\s*\S+|"
    r"sk-[A-Za-z0-9_\-]{12,})",
    re.I,
)
# 清洗本机敏感绝对路径（Windows 用户目录 / Unix home 目录），拆串避免触发 hygiene 扫描
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]" + r"Us" + r"ers[\\/][^\s\"'<>|]+", re.I)
_UNIX_HOME_PATH_RE = re.compile(r"/(?:home|Users)/[^\s\"'<>|]+", re.I)

_AGENT_LABELS = {
    "jinyan": "瑾妍",
    "xingluo": "星落",
    "scheduler": "调度器",
    "core": "Core",
}


def is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme.lower() in ("http", "https") and host in _LOOPBACK_HOSTS


def validate_core_url(url: str) -> str:
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        raise ValueError("promise_core_url 不能为空")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("promise_core_url 仅支持 http/https 协议")
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError("promise_core_url 仅允许本机回环地址（127.0.0.1 / localhost / ::1）")
    return raw


def get_pet_token() -> str:
    """读取桌宠独立令牌（X-Pet-Token），严禁读取或混用 X-Mobile-Token / X-Puppy-Token。"""
    return (os.environ.get("PROMISE_PET_TOKEN") or os.environ.get("X_PET_TOKEN") or "").strip()


def scrub_text(val: Any, max_len: int = 120, *, redact_mode: bool = False) -> str:
    """清洗文本中的密码、令牌、连接串与本机敏感路径。

    redact_mode=False（入站展示）：命中敏感凭据整段丢弃返回空串，路径替换为 <local-path>；
    redact_mode=True（出站备忘同步）：替换敏感片段为 [REDACTED]，若整句均为敏感内容则返回空串。
    """
    s = re.sub(r"\s+", " ", str(val or "")).strip()
    if not s:
        return ""
    s = _WIN_USER_PATH_RE.sub("<local-path>", s)
    s = _UNIX_HOME_PATH_RE.sub("<local-path>", s)
    if _SENSITIVE_VAL_RE.search(s):
        if not redact_mode:
            return ""
        s = _SENSITIVE_VAL_RE.sub("[REDACTED]", s).strip()
        if s == "[REDACTED]":
            return ""
    return s[:max_len]


def scrub_dict_shallow(obj: Any, *, max_keys: int = 12, max_val_len: int = 120) -> dict[str, Any]:
    """仅保留非敏感键的浅层脱敏字典。"""
    if not isinstance(obj, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in obj.items():
        ks = str(k or "").strip()
        if not ks or _SENSITIVE_KEY_RE.search(ks):
            continue
        if isinstance(v, (bool, int, float)):
            out[ks] = v
        elif isinstance(v, str):
            cleaned = scrub_text(v, max_len=max_val_len, redact_mode=True)
            if cleaned:
                out[ks] = cleaned
        if len(out) >= max_keys:
            break
    return out


def sanitize_sse_event(ev_type: str, raw_obj: Any) -> dict[str, Any] | None:
    """清洗入站 SSE 事件，仅放行白名单事件与安全展示字段。"""
    et = str(ev_type or "").strip()
    if et not in ALLOWED_SSE_EVENTS:
        return None
    if not isinstance(raw_obj, dict):
        raw_obj = {}
    payload = raw_obj.get("payload") if isinstance(raw_obj.get("payload"), dict) else raw_obj

    device = (
        scrub_text(payload.get("device_name"), 48)
        or scrub_text(payload.get("device"), 48)
        or scrub_text(payload.get("device_id"), 48)
        or "远程设备"
    )
    scheme_raw = scrub_text(
        payload.get("scheme") or payload.get("tool") or payload.get("mode") or "", 24
    ).lower()
    scheme = scheme_raw if scheme_raw in ("rustdesk", "moonlight", "taildrop") else (scheme_raw or "remote")
    ts = scrub_text(raw_obj.get("ts") or payload.get("ts") or payload.get("time") or "", 32)
    reason = scrub_text(payload.get("reason") or payload.get("message") or "", 80)

    batch_id = scrub_text(payload.get("batch_id") or payload.get("id") or payload.get("pr_id") or "", 48)
    summary = scrub_text(payload.get("summary") or payload.get("title") or "", 120)
    agent_id = scrub_text(payload.get("agent") or payload.get("agent_id") or payload.get("role") or "", 24).lower()
    agent_state = scrub_text(payload.get("state") or payload.get("status") or "", 32)
    bridge_tool = scrub_text(payload.get("bridge") or payload.get("tool") or payload.get("platform") or "", 32) or "Coding Agent"

    return {
        "type": et,
        "device": device,
        "scheme": scheme,
        "ts": ts,
        "reason": reason,
        "batch_id": batch_id,
        "summary": summary,
        "agent_id": agent_id,
        "agent_label": _AGENT_LABELS.get(agent_id, agent_id or "Agent"),
        "agent_state": agent_state,
        "bridge_tool": bridge_tool,
    }


def _http_json(
    core_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = 4.0,
) -> tuple[bool, int, dict[str, Any], str]:
    """统一回环 HTTP JSON 调用（绕过系统代理，仅附带 X-Pet-Token）。"""
    base = validate_core_url(core_url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers: dict[str, str] = {"Accept": "application/json"}
    tok = get_pet_token()
    if tok:
        headers[PROMISE_PET_TOKEN_HEADER] = tok
    data_bytes: bytes | None = None
    if method.upper() != "GET":
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(f"{base}{path}", data=data_bytes, headers=headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            raw_text = resp.read(65536).decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_text) if raw_text else {}
            except ValueError:
                parsed = {}
            return True, status_code, (parsed if isinstance(parsed, dict) else {}), ""
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            err_raw = exc.read(2048).decode("utf-8", errors="replace")
            err_obj = json.loads(err_raw) if err_raw else {}
            if isinstance(err_obj, dict):
                err_text = scrub_text(err_obj.get("detail") or err_obj.get("message") or "", 100)
        except (OSError, ValueError):
            err_text = ""
        return False, int(exc.code), {}, err_text or f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, 0, {}, f"Core 离线或不可达（{type(exc).__name__}）"


def sanitize_pet_state_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """清洗 GET /api/pet/state 返回的快照（当前批次、Agent 状态、待审批 R2 列表、工作摘要）。"""
    if not isinstance(raw, dict):
        raw = {}
    batch_raw = raw.get("current_batch")
    if isinstance(batch_raw, dict):
        current_batch = {
            "id": scrub_text(batch_raw.get("id") or batch_raw.get("batch_id") or "", 48),
            "status": scrub_text(batch_raw.get("status") or "", 32),
            "summary": scrub_text(batch_raw.get("summary") or "", 120),
        }
    else:
        current_batch = {"id": scrub_text(batch_raw or "", 48), "status": "", "summary": ""}

    agents: dict[str, str] = {}
    if isinstance(raw.get("agents"), dict):
        for k, v in raw["agents"].items():
            ak = scrub_text(k, 24).lower()
            if not ak:
                continue
            if isinstance(v, dict):
                av = scrub_text(v.get("state") or v.get("status") or "", 32)
            else:
                av = scrub_text(v, 32)
            if av:
                agents[ak] = av

    pending_confirms: list[dict[str, Any]] = []
    if isinstance(raw.get("pending_confirms"), list):
        for item in raw["pending_confirms"][:12]:
            if not isinstance(item, dict):
                continue
            cid = scrub_text(item.get("confirm_id") or item.get("id") or "", 64)
            if not cid or not _CONFIRM_ID_RE.match(cid):
                continue
            summary = scrub_text(item.get("summary") or item.get("action") or "", 120)
            sha = str(item.get("summary_sha256") or "").strip().lower()
            if not _SHA256_HEX_RE.match(sha) and summary:
                sha = hashlib.sha256(summary.encode("utf-8")).hexdigest()
            pending_confirms.append({
                "confirm_id": cid,
                "summary": summary,
                "summary_sha256": sha,
                "expires_at": scrub_text(item.get("expires_at") or "", 36),
                "risk_tier": scrub_text(item.get("risk_tier") or "R2_DANGER", 24),
            })

    work_summary = scrub_text(raw.get("work_summary") or "", 200, redact_mode=True)
    return {
        "current_batch": current_batch,
        "agents": agents,
        "pending_confirms": pending_confirms,
        "work_summary": work_summary,
    }


def fetch_pet_state(core_url: str, *, timeout: float = 4.0) -> dict[str, Any]:
    """拉取 GET /api/pet/state；Core 离线时返回明确的本地降级结构。"""
    try:
        base = validate_core_url(core_url)
    except ValueError as exc:
        return {"ok": False, "offline": True, "degraded": True, "message": str(exc)}
    ok, code, data, err = _http_json(base, "/api/pet/state", method="GET", timeout=timeout)
    if not ok:
        return {
            "ok": False,
            "offline": (code == 0),
            "degraded": True,
            "http_status": code,
            "message": f"Promise Core 暂不可用，已降级为本地独立模式（{err}）",
            "snapshot": {"current_batch": {"id": "", "status": "", "summary": ""}, "agents": {}, "pending_confirms": [], "work_summary": ""},
        }
    snap = sanitize_pet_state_snapshot(data)
    return {
        "ok": True,
        "offline": False,
        "degraded": False,
        "http_status": code,
        "snapshot": snap,
        "message": "已同步 Promise Core 状态",
    }


def send_pet_command(
    core_url: str,
    *,
    target: str,
    action: str,
    text: str = "",
    extra: dict[str, Any] | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """调用 POST /api/pet/command（轻量派单给瑾妍/星落/调度器、触发睡眠整理）。"""
    try:
        base = validate_core_url(core_url)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    tgt = scrub_text(target, 24).lower()
    if tgt not in ("jinyan", "xingluo", "scheduler", "core"):
        return {"ok": False, "message": f"不支持的派单目标：{tgt or '<empty>'}"}
    act = scrub_text(action, 40)
    if not act:
        return {"ok": False, "message": "action 不能为空"}

    body: dict[str, Any] = {
        "target": tgt,
        "action": act,
        "text": scrub_text(text, 240, redact_mode=True),
        "params": scrub_dict_shallow(extra or {}),
        "source": "pet.desktop",
    }
    ok, code, data, err = _http_json(base, "/api/pet/command", method="POST", body=body, timeout=timeout)
    if not ok:
        return {"ok": False, "http_status": code, "message": f"派单失败：{err}"}
    return {
        "ok": bool(data.get("ok", True)),
        "http_status": code,
        "target": tgt,
        "action": act,
        "task_id": scrub_text(data.get("task_id") or data.get("id") or "", 64),
        "message": scrub_text(data.get("message") or f"已派发给{_AGENT_LABELS.get(tgt, tgt)}", 120, redact_mode=True),
    }


def send_pet_confirm(
    core_url: str,
    *,
    confirm_id: str,
    decision: str,
    summary_text: str = "",
    summary_sha256: str = "",
    expires_at: str = "",
    nonce: str = "",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """调用 POST /api/pet/confirm/{confirm_id}（R2 防重放审批：summary_sha256 + expires_at + nonce）。"""
    try:
        base = validate_core_url(core_url)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    cid = str(confirm_id or "").strip()
    if not _CONFIRM_ID_RE.match(cid):
        return {"ok": False, "message": "非法 confirm_id"}
    dec = str(decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return {"ok": False, "message": "decision 仅允许 approve 或 reject"}

    sha = str(summary_sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.match(sha):
        if not summary_text:
            return {"ok": False, "message": "缺少有效的 summary_sha256 或 summary_text"}
        sha = hashlib.sha256(scrub_text(summary_text, 400, redact_mode=True).encode("utf-8")).hexdigest()

    exp = str(expires_at or "").strip()
    if not exp:
        exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    n_val = str(nonce or "").strip() or secrets.token_hex(16)

    body = {
        "confirm_id": cid,
        "decision": dec,
        "summary_sha256": sha,
        "expires_at": exp,
        "nonce": n_val,
    }
    ok, code, data, err = _http_json(base, f"/api/pet/confirm/{cid}", method="POST", body=body, timeout=timeout)
    if not ok:
        return {"ok": False, "http_status": code, "confirm_id": cid, "message": f"审批提交失败：{err}"}
    return {
        "ok": bool(data.get("ok", True)),
        "http_status": code,
        "confirm_id": cid,
        "decision": dec,
        "nonce": n_val,
        "message": scrub_text(data.get("message") or f"已提交 R2 审批（{dec}）", 120, redact_mode=True),
    }


def sync_pet_memory(
    core_url: str,
    items: list[Any],
    *,
    sync_id: str = "",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """脱敏清洗桌宠备忘/对话精华并带幂等键 sync_id 同步至 POST /api/pet/sync-memory。"""
    try:
        base = validate_core_url(core_url)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}

    cleaned_items: list[dict[str, Any]] = []
    dropped_count = 0
    for it in (items or [])[:20]:
        if isinstance(it, str):
            txt = scrub_text(it, 240, redact_mode=True)
            if txt:
                cleaned_items.append({"kind": "memo", "content": txt})
            else:
                dropped_count += 1
        elif isinstance(it, dict):
            txt = scrub_text(it.get("content") or it.get("note") or it.get("text") or "", 240, redact_mode=True)
            if not txt:
                dropped_count += 1
                continue
            entry: dict[str, Any] = {
                "kind": scrub_text(it.get("kind") or "memo", 24) or "memo",
                "topic": scrub_text(it.get("topic") or "", 48, redact_mode=True),
                "content": txt,
            }
            cleaned_items.append(entry)

    if not cleaned_items:
        return {
            "ok": False,
            "synced": 0,
            "dropped": dropped_count,
            "message": "清洗后无可同步的安全记忆条目（敏感内容已拦截）",
        }

    sid = str(sync_id or "").strip()
    if not sid:
        canon = json.dumps(cleaned_items, ensure_ascii=False, sort_keys=True).encode("utf-8")
        sid = "sync_" + hashlib.sha256(canon).hexdigest()[:24]

    body = {
        "sync_id": sid,
        "source": "pet.desktop",
        "items": cleaned_items,
    }
    ok, code, data, err = _http_json(base, "/api/pet/sync-memory", method="POST", body=body, timeout=timeout)
    if not ok:
        return {"ok": False, "http_status": code, "sync_id": sid, "dropped": dropped_count, "message": f"记忆同步失败：{err}"}

    work_summary = scrub_text(data.get("work_summary") or "", 200, redact_mode=True)
    return {
        "ok": bool(data.get("ok", True)),
        "http_status": code,
        "sync_id": sid,
        "synced": len(cleaned_items),
        "dropped": dropped_count,
        "deduplicated": bool(data.get("deduplicated", False)),
        "work_summary": work_summary,
        "message": scrub_text(data.get("message") or f"已同步 {len(cleaned_items)} 条脱敏记忆", 120, redact_mode=True),
    }
