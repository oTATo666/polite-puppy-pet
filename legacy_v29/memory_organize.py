# -*- coding: utf-8 -*-
r"""
记忆离线整理（P1-1 第二半）
==========================

规则抽取器的覆盖本来就低（用户消息中位数 7 个字，20 条正则兜不住），
所以每天再做一次"回头看"：把**新增的对话**交给云端模型归成
事实 / 关系 / 情绪摘要，写进记忆库，来源标记 `by=model`，置信度不超过 0.6。

四条边界（都写死在这里，不做成可配项）
--------------------------------------
1. **默认关**。开启会把你和她的聊天发到云端接口，属于 P0-3 管的外发行为，
   必须由用户在设置页显式打开，并在打开时看到外发提示。
2. **只发新增的对话**，按 episodes.id 递增，一次最多 60 条 / 3000 字；
   发过的不重发（游标存在 记忆\organize_state.json）。
3. **不覆盖规则抽出来的事实**：merge_facts 遇到同 key 相似值只做合并，
   模型给的值置信度封顶 0.6，规则给的 1.0 不会被降级。
4. **失败不抛**：网络/额度/解析任何一步出错都只记状态，等下一次。

对外只有三个函数：status() / run() / set_enabled()，都不 import main，
由 main.py 传数据库和状态文件路径进来，避免循环依赖。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

# 一次整理最多看多少条 / 多少字：控制上下文长度，别把整天的聊天一次塞进去
MAX_ITEMS = 60
MAX_CHARS = 3000
# 少于这么多条就不值得跑一次云端
MIN_ITEMS = 5
# 模型给的事实置信度封顶（方案要求 ≤ 0.6）
MODEL_CONF = 0.6
# 一次最多收几条，防模型话痨
MAX_FACTS = 6
MAX_RELATIONS = 2

TIMEOUT = 45.0

SYSTEM_PROMPT = (
    "你在帮一个桌面陪伴程序整理记忆。输入是一段「他」和「她」的聊天记录。\n"
    "只输出一个 JSON 对象，不要解释、不要 markdown 代码块。格式：\n"
    '{"facts":[{"key":"称呼|学校|喜欢|讨厌|作息|计划|情绪|其他","value":"具体值"}],'
    '"relations":[{"kind":"shared_event|promise","title":"短标题","detail":"一句话"}],'
    '"mood":"他这段时间的情绪，一句话"}\n'
    "规则：\n"
    "1. 只抽「他」明确说过或强烈暗示的；拿不准就不要写；不许编。\n"
    "2. facts 每条 value 不超过 20 字，最多 6 条；没有就给空数组。\n"
    "3. relations 只记「一起发生过的事」和「他答应过 / 她答应过的事」，最多 2 条。\n"
    "4. 抽不出来就全部给空数组，mood 给空字符串。"
)


# ---------------------------------------------------------------- 状态文件
def _load_state(state_path: Path) -> dict:
    state = {"enabled": False, "last_day": "", "last_episode_id": 0,
             "last_run_at": 0, "last_result": {}}
    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            state.update({k: v for k, v in data.items() if k in state})
    except (OSError, ValueError):
        pass
    return state


def _save_state(state_path: Path, state: dict) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- 云端调用
def _chat(base_url: str, api_key: str, model: str, transcript: str) -> str:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": transcript}],
        "temperature": 0.2,
        "max_tokens": 700,
        "stream": False,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer %s" % api_key,
                 "User-Agent": "PolitePuppy/2.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", "replace")
    data = json.loads(raw)
    content = (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    return str(content)


def _parse_json(text: str) -> dict:
    """从模型回复里抠出 JSON 对象（容忍 ```json 围栏和前后废话）。"""
    t = str(text or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    start = t.find("{")
    end = t.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(t[start:end + 1])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- 取新增对话
def _recent_episodes(db_path: Path, after_id: int, limit: int) -> list:
    """取 id > after_id 的在用对话（他 + 她），按 id 升序（把积压的先做完）。"""
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, role, text FROM episodes "
            "WHERE deleted=0 AND id>? AND role IN ('user','assistant') "
            "ORDER BY id LIMIT ?", (int(after_id), int(limit))).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _max_episode_id(db_path: Path) -> int:
    """库里最大的 episode id（用来把游标"从现在开始"，不回头啃历史）。"""
    if not db_path.is_file():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        row = conn.execute("SELECT max(id) FROM episodes").fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _transcript(rows: list) -> str:
    """拼成紧凑对话，控字数（从最新往回收，保证看到的是最近的部分）。"""
    lines = []
    total = 0
    for row in reversed(rows):
        who = "他" if str(row.get("role")) == "user" else "她"
        text = re.sub(r"\s+", " ", str(row.get("text") or "")).strip()
        if not text:
            continue
        if len(text) > 120:
            text = text[:120] + "…"
        line = "%s：%s" % (who, text)
        if total + len(line) > MAX_CHARS:
            break
        lines.append(line)
        total += len(line)
    return "\n".join(reversed(lines))


# ---------------------------------------------------------------- 写入
def _write(db_path: Path, data: dict) -> dict:
    """把模型给的东西写进库：facts（by=model，conf≤0.6）+ relations + 情绪。"""
    out = {"facts": 0, "relations": 0, "mood": "", "skipped": 0}
    facts = data.get("facts") if isinstance(data.get("facts"), list) else []
    rels = data.get("relations") if isinstance(data.get("relations"), list) else []
    mood = str(data.get("mood") or "").strip()[:40]

    items = []
    for it in facts[:MAX_FACTS]:
        if not isinstance(it, dict):
            out["skipped"] += 1
            continue
        key = str(it.get("key") or "").strip()[:32]
        value = str(it.get("value") or "").strip()[:60]
        if not key or not value or len(value) > 30:
            out["skipped"] += 1
            continue
        items.append({"key": key, "value": value,
                      "confidence": MODEL_CONF, "by": "model"})
    if mood:
        items.append({"key": "情绪", "value": mood,
                      "confidence": MODEL_CONF, "by": "model"})

    conn = sqlite3.connect(str(db_path), timeout=15)
    try:
        if items:
            # 复用规则抽取器的合并逻辑（墓碑不复活，只记 suppressed），两边口径一致
            try:
                import memory_extract as ME
            except ImportError:      # 独立运行时补上 tools 目录
                import sys
                sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
                import memory_extract as ME
            store = ME.merge_facts(conn, items, evidence="organize")
            out["facts"] = int(store.get("inserted", 0))
        now = int(time.time() * 1000)
        for it in rels[:MAX_RELATIONS]:
            if not isinstance(it, dict):
                continue
            title = str(it.get("title") or "").strip()[:200]
            if not title:
                continue
            kind = str(it.get("kind") or "shared_event")[:32]
            if kind not in ("shared_event", "promise", "intimacy"):
                kind = "shared_event"
            conn.execute(
                "INSERT INTO relations(kind, title, detail, ts, status) "
                "VALUES (?,?,?,?,?)",
                (kind, title, str(it.get("detail") or "")[:2000] or None,
                 now, "open"))
            out["relations"] += 1
        conn.commit()
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    out["mood"] = mood
    return out


# ---------------------------------------------------------------- 对外接口
def status(db_path: Path, state_path: Path) -> dict:
    """给设置页看的状态：开没开、上次什么时候跑的、跑出几条、为什么没跑。"""
    st = _load_state(Path(state_path))
    today = time.strftime("%Y-%m-%d")
    key = _env_key()
    return {
        "ok": True,
        "enabled": bool(st.get("enabled")),
        "last_day": st.get("last_day") or "",
        "last_run_at": st.get("last_run_at") or 0,
        "last_episode_id": st.get("last_episode_id") or 0,
        "last_result": st.get("last_result") or {},
        "has_key": bool(key),
        "can_run": bool(st.get("enabled")) and bool(key),
        "ran_today": (st.get("last_day") == today),
        "today": today,
        "model": _env_model(),
        "limit": {"items": MAX_ITEMS, "chars": MAX_CHARS},
    }


def set_enabled(db_path: Path, state_path: Path, enabled: bool) -> dict:
    """开 / 关。

    开启的那一刻如果还没有游标，就把游标定在"当前最新一条"——
    只整理**开启之后**的新对话，绝不把历史几万条一次性发到云端。
    """
    st = _load_state(Path(state_path))
    st["enabled"] = bool(enabled)
    if enabled and not st.get("last_episode_id"):
        st["last_episode_id"] = _max_episode_id(Path(db_path))
        st["cursor_from"] = "enable"
    _save_state(Path(state_path), st)
    return {"ok": True, "enabled": st["enabled"],
            "cursor": int(st.get("last_episode_id") or 0)}


def run(db_path: Path, state_path: Path, force: bool = False) -> dict:
    """跑一次整理。force=True 忽略"今天跑过"和开关（设置页手动点）。"""
    db_path = Path(db_path)
    state_path = Path(state_path)
    st = _load_state(state_path)
    today = time.strftime("%Y-%m-%d")

    if not force and not st.get("enabled"):
        return {"ok": False, "skipped": "off", "message": "离线整理没开"}
    key = _env_key()
    if not key:
        return {"ok": False, "skipped": "no_key",
                "message": "没配云端 Key（.env 里的 DEEPSEEK_API_KEY），整理不外发"}
    if not force and st.get("last_day") == today:
        return {"ok": False, "skipped": "done_today",
                "message": "今天已经整理过了"}

    rows = _recent_episodes(db_path, int(st.get("last_episode_id") or 0), MAX_ITEMS)
    if len(rows) < (1 if force else MIN_ITEMS):
        return {"ok": False, "skipped": "too_few",
                "message": "新增对话不足 %d 条，先攒着" % MIN_ITEMS,
                "count": len(rows)}

    transcript = _transcript(rows)
    try:
        raw = _chat(_env_base(), key, _env_model(), transcript)
    except urllib.error.HTTPError as exc:
        st["last_result"] = {"ok": False, "message": "HTTP %s" % exc.code,
                             "at": int(time.time() * 1000)}
        _save_state(state_path, st)
        return {"ok": False, "skipped": "http", "message": "HTTP %s" % exc.code}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        st["last_result"] = {"ok": False, "message": "连不上：%s" % exc,
                             "at": int(time.time() * 1000)}
        _save_state(state_path, st)
        return {"ok": False, "skipped": "offline", "message": "连不上云端接口"}
    except ValueError as exc:
        return {"ok": False, "skipped": "bad_json", "message": str(exc)[:120]}

    data = _parse_json(raw)
    if not data:
        st["last_result"] = {"ok": False, "message": "模型没给出可解析的 JSON",
                             "at": int(time.time() * 1000)}
        _save_state(state_path, st)
        return {"ok": False, "skipped": "unparsable",
                "message": "模型没给出可解析的 JSON"}

    written = _write(db_path, data)
    st.update({
        "last_day": today,
        "last_episode_id": int(rows[-1].get("id") or 0),
        "last_run_at": int(time.time() * 1000),
        "last_result": {"ok": True, "scanned": len(rows), "written": written,
                        "at": int(time.time() * 1000)},
    })
    _save_state(state_path, st)
    return {"ok": True, "skipped": "", "scanned": len(rows),
            "written": written, "message": "整理完了"}


# ---------------------------------------------------------------- 配置来源
def _env_base() -> str:
    import os
    return (os.environ.get("DEEPSEEK_BASE_URL")
            or os.environ.get("OLLAMA_BASE_URL")
            or "https://api.deepseek.com/v1").strip().rstrip("/")


def _env_model() -> str:
    import os
    return (os.environ.get("DEEPSEEK_MODEL")
            or os.environ.get("OLLAMA_MODEL")
            or "deepseek-chat").strip()


def _env_key() -> str:
    import os
    return (os.environ.get("DEEPSEEK_API_KEY")
            or os.environ.get("OLLAMA_API_KEY") or "").strip()


# ===========================================================================
# R6-B：休眠记忆巩固引擎（不 import main；零外发优先；事务可中断可重入）
# ===========================================================================
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _is_loopback_url(url: str) -> bool:
    import urllib.parse
    try:
        host = (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
        return host in _LOOPBACK_HOSTS
    except ValueError:
        return False


def _probe_loopback_ollama(base_url: str) -> str:
    """仅当 base_url 为回环地址时探测本机 Ollama，返回可用模型名；不可用返回空串。"""
    if not base_url or not _is_loopback_url(base_url):
        return ""
    root = re.sub(r"/v1/?$", "", base_url.strip().rstrip("/"))
    req = urllib.request.Request(root + "/api/tags", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        models = data.get("models") or []
        if models and isinstance(models[0], dict):
            return str(models[0].get("name") or "").strip()
    except Exception:
        return ""
    return ""


def _local_rule_extract(rows: list) -> dict:
    """纯本地规则兜底提炼（零网络调用）：从用户对话中抽取基础事实。"""
    facts = []
    seen = set()
    try:
        import memory_extract as ME
    except ImportError:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
        import memory_extract as ME
    for row in rows:
        if str(row.get("role")) != "user":
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        try:
            got = ME.extract_facts(text) if hasattr(ME, "extract_facts") else []
        except Exception:
            got = []
        for f in got:
            if not isinstance(f, dict):
                continue
            k = str(f.get("key") or "").strip()[:32]
            v = str(f.get("value") or "").strip()[:60]
            if k and v and (k, v) not in seen:
                seen.add((k, v))
                facts.append({"key": k, "value": v})
                if len(facts) >= MAX_FACTS:
                    break
        if len(facts) >= MAX_FACTS:
            break
    return {"facts": facts, "relations": [], "mood": ""}



# ===========================================================================
# v2.0 学术采纳增强：LightMem 感觉噪声过滤 + arXiv 2605.08538 去重优先 / 重要度分级 / 分层遗忘
# ===========================================================================
HALF_LIFE_DAYS = 29.0  # arXiv 2605.08538 最优半衰期实证值（约 29 天）

# LightMem 感觉层：纯口头禅 / 极短低信息量水词（过滤不进入事实提炼，降低噪声）
_SENSORY_NOISE_SET = {
    "嗯", "嗯嗯", "嗯呐", "哦", "哦哦", "噢", "昂", "啊", "额", "呃",
    "哈哈", "哈哈哈", "哈哈哈哈", "嘿嘿", "嘻嘻", "666", "6", "ok", "okay",
    "好", "好的", "好哒", "好滴", "行", "行吧", "中", "中中中", "收到",
    "拜拜", "晚安", "早安", "午安", "在吗", "在", "来了", "哦了", "嗯哼",
}
_PURE_PUNCT_OR_EMOJI_RE = re.compile(r"^[\s\W_0-9]+$", re.UNICODE)

# 核心实体/关系高权键（确定性重要度加权，不依赖外部 LLM）
_HIGH_SALIENCE_KEYS = {"称呼", "学校", "喜欢", "讨厌", "作息", "计划", "忌讳", "界限", "生日", "目标"}


def is_sensory_noise(text: str) -> bool:
    """LightMem 感觉噪声判定：极短纯语气词/标点/表情判定为噪声。"""
    t = re.sub(r"[\s，。！？!?~～、,.…]+", "", str(text or "")).lower()
    if not t:
        return True
    if t in _SENSORY_NOISE_SET:
        return True
    if len(t) <= 1 and _PURE_PUNCT_OR_EMOJI_RE.match(t):
        return True
    return False


def filter_sensory_noise(rows: list) -> tuple[list, int]:
    """过滤纯低信息量水词，返回 (保留行列表, 过滤条数)。"""
    kept = []
    filtered = 0
    for r in rows or []:
        txt = str(r.get("text") or "").strip()
        if is_sensory_noise(txt):
            filtered += 1
            continue
        kept.append(r)
    return kept, filtered


def _norm_fact_val(val: str) -> str:
    return re.sub(r"[\s，。！？!?、,.：:；;\"'“”‘’]+", "", str(val or "")).lower()


def score_fact_importance(row: dict, now_ms: int | None = None) -> float:
    """arXiv 2605.08538 确定性重要度评分（0.0~1.0，零 LLM 调用）。

    综合：规则/置信度权威（0.45）+ 近因半衰期 29 天（0.30）+ 实体键显著度（0.15）+ 信息密度（0.10）。
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    conf = max(0.0, min(1.0, float(row.get("confidence") or 0.5)))
    by = str(row.get("by") or "").lower()
    if by == "rule" or conf >= 1.0:
        conf = 1.0
    updated_at = int(row.get("updated_at") or 0)
    age_days = max(0.0, (now_ms - updated_at) / 86_400_000.0) if updated_at > 0 else 0.0
    recency = 0.5 ** (age_days / HALF_LIFE_DAYS)
    key = str(row.get("key") or "").strip()
    salience = 1.0 if key in _HIGH_SALIENCE_KEYS else 0.5
    val_len = len(str(row.get("value") or "").strip())
    density = min(1.0, val_len / 12.0) if val_len > 0 else 0.0
    score = 0.45 * conf + 0.30 * recency + 0.15 * salience + 0.10 * density
    return round(max(0.0, min(1.0, score)), 4)


def compute_forgetting_tier(age_days: float, importance: float, confidence: float) -> str:
    """arXiv 2605.08538 分层遗忘梯度（full -> summary -> bullet -> tombstone，物理不删）。"""
    if float(confidence or 0.0) >= 1.0:
        return "full"
    decayed = float(importance or 0.0) * (0.5 ** (max(0.0, float(age_days or 0.0)) / HALF_LIFE_DAYS))
    if decayed >= 0.45:
        return "full"
    if decayed >= 0.25:
        return "summary"
    if decayed >= 0.12:
        return "bullet"
    return "tombstone"


def consolidate_sleep(
    db_path: Path,
    state_path: Path,
    backup_fn,
    cancel_check=None,
    allow_cloud: bool = False,
    local_llm=None,
    dedup_first: bool = True,
    noise_filter: bool = True,
    enable_maturation: bool = False,
    enable_reconsolidation: bool = False,
) -> dict:
    """休眠记忆巩固四步流水线（每步独立事务 + 检查 cancel_check，物理不删）。

    返回 {"ok": bool, "cancelled": bool, "digest": {...}, "message": str}
    """
    db_path = Path(db_path)
    state_path = Path(state_path)
    cancelled = lambda: bool(cancel_check and cancel_check())

    digest = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "local_rules",
        "policy": "dedup_first" if dedup_first else "legacy",
        "episodes_scanned": 0,
        "noise_filtered": 0,
        "facts_added": 0,
        "dedup_merged": 0,
        "facts_superseded": 0,
        "facts_decayed": 0,
        "tier_counts": {"full": 0, "summary": 0, "bullet": 0, "tombstone": 0},
        "experimental": {
            "maturation": bool(enable_maturation),
            "reconsolidation": bool(enable_reconsolidation),
        },
        "backup_name": "",
        "summary_lines": [],
    }

    # 0) 休眠前快照：备份失败则中止，不做任何写入
    try:
        bak = backup_fn() if callable(backup_fn) else None
    except Exception as exc:
        digest["summary_lines"].append("休眠前快照失败：%s，已中止整理" % exc)
        return {"ok": False, "cancelled": False, "digest": digest,
                "message": "休眠前快照失败，已中止整理"}
    if bak is None:
        digest["summary_lines"].append("休眠前快照失败，未改动记忆库")
        return {"ok": False, "cancelled": False, "digest": digest,
                "message": "休眠前快照失败，未改动记忆库"}
    digest["backup_name"] = Path(str(bak)).name if bak else ""

    if not db_path.is_file():
        digest["summary_lines"].append("记忆库尚未创建，本次无需整理")
        return {"ok": True, "cancelled": False, "digest": digest, "message": "无需整理"}

    if cancelled():
        digest["summary_lines"].append("唤醒中断，整理已安全停止")
        return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}

    # 1) 路由选择（严格零外发优先）
    import os
    mode = "local_rules"
    ollama_base = (os.environ.get("OLLAMA_BASE_URL") or "").strip()
    ollama_model = (os.environ.get("OLLAMA_MODEL") or "").strip()
    if callable(local_llm):
        mode = "ollama_local"
    elif ollama_base and _is_loopback_url(ollama_base):
        probed = _probe_loopback_ollama(ollama_base)
        if probed:
            mode = "ollama_local"
            ollama_model = ollama_model or probed
    if mode == "local_rules" and allow_cloud and _env_key():
        mode = "cloud"
    digest["mode"] = mode

    # 步骤 ①：增量汇总（按 organize_state.json 游标）
    st = _load_state(state_path)
    cursor = int(st.get("last_episode_id") or 0)
    rows = _recent_episodes(db_path, cursor, MAX_ITEMS)
    digest["episodes_scanned"] = len(rows)

    if cancelled():
        digest["summary_lines"].append("唤醒中断，未写入新记忆")
        return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}

    if rows:
        effective_rows = rows
        if noise_filter:
            effective_rows, filtered_n = filter_sensory_noise(rows)
            digest["noise_filtered"] = int(filtered_n)
        transcript = _transcript(effective_rows) if effective_rows else ""
        extracted: dict = {}
        if not effective_rows:
            extracted = {}
        elif mode == "ollama_local":
            try:
                if callable(local_llm):
                    raw = local_llm(transcript)
                else:
                    v1 = ollama_base.rstrip("/")
                    if not v1.endswith("/v1"):
                        v1 = v1 + "/v1"
                    raw = _chat(v1, os.environ.get("OLLAMA_API_KEY") or "ollama",
                                ollama_model or "qwen2.5", transcript)
                extracted = _parse_json(raw)
            except Exception:
                mode = "local_rules"
                digest["mode"] = mode
                extracted = _local_rule_extract(effective_rows)
        elif mode == "cloud":
            try:
                raw = _chat(_env_base(), _env_key(), _env_model(), transcript)
                extracted = _parse_json(raw)
            except Exception:
                mode = "local_rules"
                digest["mode"] = mode
                extracted = _local_rule_extract(effective_rows)
        else:
            extracted = _local_rule_extract(effective_rows)

        if cancelled():
            digest["summary_lines"].append("唤醒中断，增量整理已取消")
            return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}

        if extracted and (extracted.get("facts") or extracted.get("relations") or extracted.get("mood")):
            written = _write(db_path, extracted)
            digest["facts_added"] = int(written.get("facts", 0))

        # 更新游标（重入不重复扫）
        st["last_episode_id"] = int(rows[-1].get("id") or cursor)
        st["last_run_at"] = int(time.time() * 1000)
        _save_state(state_path, st)

    if cancelled():
        digest["summary_lines"].append("唤醒中断，已完成增量扫描")
        return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}

    # 步骤 ②-a（v2.0 arXiv 2605.08538）：去重优先（不激进摘要），同 key 归一化重复值先软归档
    if dedup_first:
        conn_d = sqlite3.connect(str(db_path), timeout=15)
        conn_d.row_factory = sqlite3.Row
        try:
            conn_d.execute("BEGIN IMMEDIATE")
            all_active = conn_d.execute(
                "SELECT id, key, value, confidence, updated_at, by FROM facts "
                "WHERE deleted=0 ORDER BY confidence DESC, updated_at DESC, id DESC"
            ).fetchall()
            seen_norm: set[tuple[str, str]] = set()
            dedup_n = 0
            for it in all_active:
                if cancelled():
                    conn_d.rollback()
                    digest["summary_lines"].append("唤醒中断，去重事务已回滚")
                    return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}
                nk = (str(it["key"] or "").strip(), _norm_fact_val(it["value"]))
                if nk in seen_norm:
                    if float(it["confidence"] or 0.0) < 1.0:
                        conn_d.execute("UPDATE facts SET deleted=1 WHERE id=?", (int(it["id"]),))
                        dedup_n += 1
                else:
                    seen_norm.add(nk)
            conn_d.commit()
            digest["dedup_merged"] = dedup_n
        except sqlite3.Error:
            try:
                conn_d.rollback()
            except sqlite3.Error:
                pass
        finally:
            conn_d.close()

    # 步骤 ②：冲突归档（软标记 deleted=1，绝不覆盖 confidence>=1.0 的规则事实）
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup_keys = conn.execute(
            "SELECT key FROM facts WHERE deleted=0 GROUP BY key HAVING COUNT(*) > 1"
        ).fetchall()
        superseded = 0
        for dk in dup_keys:
            if cancelled():
                conn.rollback()
                digest["summary_lines"].append("唤醒中断，冲突归档事务已回滚")
                return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}
            k = dk["key"]
            items = conn.execute(
                "SELECT id, confidence, updated_at, by FROM facts "
                "WHERE deleted=0 AND key=? "
                "ORDER BY confidence DESC, updated_at DESC, id DESC",
                (k,),
            ).fetchall()
            # 保留最优项以及所有 confidence >= 1.0 的规则事实，其余低置信旧项软归档
            for it in items[1:]:
                conf = float(it["confidence"] or 0.0)
                if conf >= 1.0:
                    continue
                conn.execute("UPDATE facts SET deleted=1 WHERE id=?", (int(it["id"]),))
                superseded += 1
        conn.commit()
        digest["facts_superseded"] = superseded
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
    finally:
        conn.close()

    if cancelled():
        digest["summary_lines"].append("唤醒中断，已完成冲突归档")
        return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}

    # 步骤 ③：衰减（超过 90 天且置信度 < 0.4 的低置信模型事实软归档，物理不删）
    conn2 = sqlite3.connect(str(db_path), timeout=15)
    try:
        conn2.execute("BEGIN IMMEDIATE")
        cutoff_ms = int((time.time() - 90 * 86400) * 1000)
        cur = conn2.execute(
            "UPDATE facts SET deleted=1 "
            "WHERE deleted=0 AND confidence < 0.4 AND updated_at > 0 AND updated_at < ?",
            (cutoff_ms,),
        )
        if cancelled():
            conn2.rollback()
            digest["summary_lines"].append("唤醒中断，衰减事务已回滚")
            return {"ok": True, "cancelled": True, "digest": digest, "message": "已取消"}
        conn2.commit()
        digest["facts_decayed"] = int(cur.rowcount or 0)
    except sqlite3.Error:
        try:
            conn2.rollback()
        except sqlite3.Error:
            pass
    finally:
        conn2.close()

    # 步骤 ③-b（v2.0 arXiv 2605.08538）：统计分层遗忘梯度分布（只读体检，物理不删）
    conn3 = sqlite3.connect(str(db_path), timeout=15)
    conn3.row_factory = sqlite3.Row
    try:
        now_ms = int(time.time() * 1000)
        act_rows = conn3.execute(
            "SELECT key, value, confidence, updated_at, by FROM facts WHERE deleted=0"
        ).fetchall()
        for ar in act_rows:
            d = dict(ar)
            imp = score_fact_importance(d, now_ms=now_ms)
            upd = int(d.get("updated_at") or 0)
            age_d = max(0.0, (now_ms - upd) / 86_400_000.0) if upd > 0 else 0.0
            tier = compute_forgetting_tier(age_d, imp, float(d.get("confidence") or 0.0))
            digest["tier_counts"][tier] = int(digest["tier_counts"].get(tier, 0)) + 1
    except sqlite3.Error:
        pass
    finally:
        conn3.close()

    # 步骤 ④：产出「睡醒小纸条」摘要
    lines = []
    if digest["episodes_scanned"]:
        lines.append("回顾了 %d 条新对话" % digest["episodes_scanned"])
    if digest.get("noise_filtered"):
        lines.append("滤掉 %d 条纯水词噪声" % digest["noise_filtered"])
    if digest["facts_added"]:
        lines.append("记住 %d 条新事实" % digest["facts_added"])
    if digest.get("dedup_merged"):
        lines.append("去重合并 %d 条重复事实" % digest["dedup_merged"])
    if digest["facts_superseded"]:
        lines.append("归档 %d 条旧/冲突事实" % digest["facts_superseded"])
    if digest["facts_decayed"]:
        lines.append("淡化 %d 条久远低置信记忆" % digest["facts_decayed"])
    if not lines:
        lines.append("记忆库很整洁，小睡了一会儿")
    digest["summary_lines"] = lines
    return {"ok": True, "cancelled": False, "digest": digest, "message": "休眠整理完成"}
