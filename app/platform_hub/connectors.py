"""AG-5 多平台只读连接器：诺言 Core (:7100) + 校园伴读桥 (:7210) + Ollama (:11434)。

硬安全约束：
- 仅走本机回环 HTTP（127.0.0.1 / localhost），零源码耦合；
- 基于 http.client 原生直连，天然 trust_env=False、allow_redirects=False；
- connect 超时 1.5s、read 超时 3.0s、响应体流式硬上限 ≤256KB；
- 任意离线或异常服务静默降级返回 offline，绝不抛错、绝不阻塞 UI；
- 自定义 links 外链严格白名单：仅放行 https:// 与 http://127.0.0.1。
"""
from __future__ import annotations

import http.client
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from app.promise_bridge.client import PromiseClient
from app.promise_bridge.contract import (
    MAX_LIST_ITEMS,
    MAX_RESPONSE_BYTES,
    MAX_TEXT_CHARS,
    UnsafeExternalUrlError,
    UnsafeHostError,
    clamp_list,
    clean_text,
    validate_external_url,
    validate_loopback_base_url,
)

DEFAULT_PROMISE_CORE_URL = "http://127.0.0.1:7100"
DEFAULT_CAMPUS_BRIDGE_URL = "http://127.0.0.1:7210"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"

DEFAULT_CONNECT_TIMEOUT_S = 1.5
DEFAULT_READ_TIMEOUT_S = 3.0

CAMPUS_READONLY_PATHS: frozenset[str] = frozenset({
    "/healthz",
    "/api/audit/pending",
    "/api/audit/queue",
    "/api/audit/summary",
})

OLLAMA_READONLY_PATHS: frozenset[str] = frozenset({
    "/api/tags",
})


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def loopback_get_json(
    base_url: str,
    path: str,
    *,
    allowed_paths: frozenset[str] | None = None,
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[Any, str | None]:
    """对本机回环地址发起只读 GET：禁代理、禁重定向、短超时、≤256KB 上限。

    主机不在回环白名单内时抛出 UnsafeHostError。
    """
    host, port = validate_loopback_base_url(base_url)
    if not isinstance(path, str) or not path.startswith("/"):
        return None, "invalid_path"
    base_path = path.split("?", 1)[0].split("#", 1)[0]
    if ".." in base_path or "//" in base_path:
        return None, "invalid_path"
    if allowed_paths is not None and base_path not in allowed_paths:
        return None, f"path_not_allowed:{base_path}"

    conn = http.client.HTTPConnection(host, port, timeout=float(connect_timeout_s))
    try:
        conn.request(
            "GET",
            base_path,
            headers={"Accept": "application/json", "Connection": "close"},
        )
        if conn.sock is not None:
            conn.sock.settimeout(float(read_timeout_s))
        resp = conn.getresponse()
        # 严格禁止跟随任何 3xx 重定向（allow_redirects=False）
        if 300 <= resp.status < 400:
            return None, f"redirect_blocked:{resp.status}"
        if resp.status != 200:
            return None, f"http_{resp.status}"
        raw = resp.read(int(max_bytes) + 1)
        if len(raw) > int(max_bytes):
            return None, f"response_too_large:>{int(max_bytes)}"
        try:
            return json.loads(raw.decode("utf-8")), None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, "invalid_json"
    except (socket.timeout, TimeoutError):
        return None, "timeout"
    except (OSError, http.client.HTTPException) as exc:
        return None, f"connect_error:{type(exc).__name__}"
    finally:
        conn.close()


def _extract_pending_audit_count(payload: Any) -> int | None:
    """宽容解析校园伴读桥的待稽核队列计数。"""
    if isinstance(payload, list):
        return len(payload)
    if not isinstance(payload, dict):
        return None
    for key in (
        "pending_audit_count",
        "pending_count",
        "audit_pending",
        "pending_audits",
        "queue_count",
        "queue_size",
        "count",
        "total",
        "pending",
    ):
        if key not in payload:
            continue
        val = payload[key]
        if isinstance(val, bool):
            continue
        if isinstance(val, int) and val >= 0:
            return val
        if isinstance(val, list):
            return len(val)
    for list_key in ("items", "queue", "records", "tasks", "audits", "pending_items"):
        val = payload.get(list_key)
        if isinstance(val, list):
            return len(val)
    for nested_key in ("audit", "queue", "stats", "summary"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            sub = _extract_pending_audit_count(nested)
            if sub is not None:
                return sub
    return None


def probe_promise_core(
    base_url: str = DEFAULT_PROMISE_CORE_URL,
    *,
    existing_snapshot: dict[str, Any] | None = None,
    probe_live: bool = True,
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
) -> dict[str, Any]:
    """探测诺言 Core (:7100)，优先复用 promise_bridge 快照或只读客户端。"""
    checked_at = _now_iso()
    if not probe_live and isinstance(existing_snapshot, dict):
        online = bool(existing_snapshot.get("online", False))
        cards = existing_snapshot.get("pending_cards") or []
        active = existing_snapshot.get("active_tasks") or []
        proto = clean_text(existing_snapshot.get("protocol_version") or "", max_chars=40)
        return {
            "id": "promise_core",
            "name": "诺言 Core",
            "url": clean_text(base_url, max_chars=120),
            "online": online,
            "status": "online" if online else "offline",
            "protocol_version": proto or "—",
            "pending_approvals": len(cards) if isinstance(cards, list) else 0,
            "active_tasks": len(active) if isinstance(active, list) else 0,
            "detail": (
                f"在线 · {proto or 'v1.5'} · 待审批 {len(cards)} · 任务 {len(active)}"
                if online
                else "离线"
            ),
            "checked_at": checked_at,
        }

    try:
        client = PromiseClient(
            base_url=base_url,
            connect_timeout_s=connect_timeout_s,
            read_timeout_s=read_timeout_s,
        )
    except UnsafeHostError as exc:
        return {
            "id": "promise_core",
            "name": "诺言 Core",
            "url": clean_text(base_url, max_chars=120),
            "online": False,
            "status": "offline",
            "protocol_version": "—",
            "pending_approvals": 0,
            "active_tasks": 0,
            "detail": "离线（非本机回环地址）",
            "error": clean_text(str(exc), max_chars=120),
            "checked_at": checked_at,
        }

    snap = client.fetch_snapshot()
    if not snap.online:
        return {
            "id": "promise_core",
            "name": "诺言 Core",
            "url": client.base_url,
            "online": False,
            "status": "offline",
            "protocol_version": "—",
            "pending_approvals": 0,
            "active_tasks": 0,
            "detail": "离线（服务未运行）",
            "checked_at": checked_at,
        }
    return {
        "id": "promise_core",
        "name": "诺言 Core",
        "url": client.base_url,
        "online": True,
        "status": "online",
        "protocol_version": snap.protocol_version,
        "pending_approvals": len(snap.pending_cards),
        "active_tasks": len(snap.active_tasks),
        "detail": (
            f"在线 · {snap.protocol_version} · "
            f"待审批 {len(snap.pending_cards)} · 任务 {len(snap.active_tasks)}"
        ),
        "checked_at": checked_at,
    }


def probe_campus_bridge(
    base_url: str = DEFAULT_CAMPUS_BRIDGE_URL,
    *,
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
) -> dict[str, Any]:
    """只读探测校园伴读桥 (:7210) 的健康状态与待稽核队列计数。"""
    checked_at = _now_iso()
    try:
        host, port = validate_loopback_base_url(base_url)
    except UnsafeHostError as exc:
        return {
            "id": "campus_bridge",
            "name": "校园伴读桥",
            "url": clean_text(base_url, max_chars=120),
            "audit_url": "",
            "online": False,
            "status": "offline",
            "pending_audit_count": 0,
            "version": "",
            "detail": "离线（非本机回环地址）",
            "error": clean_text(str(exc), max_chars=120),
            "checked_at": checked_at,
        }

    norm_url = f"http://{host}:{port}"
    audit_url = f"{norm_url}/audit" if host == "127.0.0.1" else f"http://127.0.0.1:{port}/audit"
    health, err = loopback_get_json(
        norm_url,
        "/healthz",
        allowed_paths=CAMPUS_READONLY_PATHS,
        connect_timeout_s=connect_timeout_s,
        read_timeout_s=read_timeout_s,
    )
    if err is not None or health is None:
        return {
            "id": "campus_bridge",
            "name": "校园伴读桥",
            "url": norm_url,
            "audit_url": audit_url,
            "online": False,
            "status": "offline",
            "pending_audit_count": 0,
            "version": "",
            "detail": "离线（服务未运行）",
            "error": clean_text(err or "offline", max_chars=120),
            "checked_at": checked_at,
        }

    pending_count = _extract_pending_audit_count(health)
    if pending_count is None:
        for audit_path in ("/api/audit/pending", "/api/audit/queue", "/api/audit/summary"):
            audit_data, audit_err = loopback_get_json(
                norm_url,
                audit_path,
                allowed_paths=CAMPUS_READONLY_PATHS,
                connect_timeout_s=connect_timeout_s,
                read_timeout_s=read_timeout_s,
            )
            if audit_err is None and audit_data is not None:
                parsed = _extract_pending_audit_count(audit_data)
                if parsed is not None:
                    pending_count = parsed
                    break

    final_count = int(pending_count) if pending_count is not None else 0
    version = (
        clean_text(health.get("version") or "", max_chars=40)
        if isinstance(health, dict)
        else ""
    )
    return {
        "id": "campus_bridge",
        "name": "校园伴读桥",
        "url": norm_url,
        "audit_url": audit_url,
        "online": True,
        "status": "online",
        "pending_audit_count": final_count,
        "version": version,
        "detail": f"在线 · 待稽核 {final_count} 项" + (f" · v{version}" if version else ""),
        "checked_at": checked_at,
    }


def probe_ollama(
    base_url: str = DEFAULT_OLLAMA_URL,
    *,
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
) -> dict[str, Any]:
    """只读探测 Ollama (:11434/api/tags) 的在线模型列表。"""
    checked_at = _now_iso()
    try:
        host, port = validate_loopback_base_url(base_url)
    except UnsafeHostError as exc:
        return {
            "id": "ollama",
            "name": "Ollama 本地模型",
            "url": clean_text(base_url, max_chars=120),
            "online": False,
            "status": "offline",
            "models": [],
            "model_count": 0,
            "detail": "离线（非本机回环地址）",
            "error": clean_text(str(exc), max_chars=120),
            "checked_at": checked_at,
        }

    norm_url = f"http://{host}:{port}"
    data, err = loopback_get_json(
        norm_url,
        "/api/tags",
        allowed_paths=OLLAMA_READONLY_PATHS,
        connect_timeout_s=connect_timeout_s,
        read_timeout_s=read_timeout_s,
    )
    if err is not None or not isinstance(data, dict):
        return {
            "id": "ollama",
            "name": "Ollama 本地模型",
            "url": norm_url,
            "online": False,
            "status": "offline",
            "models": [],
            "model_count": 0,
            "detail": "离线（服务未运行）",
            "error": clean_text(err or "offline", max_chars=120),
            "checked_at": checked_at,
        }

    raw_models = clamp_list(data.get("models"), max_items=MAX_LIST_ITEMS)
    model_names: list[str] = []
    for item in raw_models:
        if isinstance(item, dict):
            name = clean_text(item.get("name") or item.get("model") or "", max_chars=120)
            if name:
                model_names.append(name)
        elif isinstance(item, str):
            name = clean_text(item, max_chars=120)
            if name:
                model_names.append(name)

    preview = "、".join(model_names[:3])
    if len(model_names) > 3:
        preview += f" 等 {len(model_names)} 个"
    detail = f"在线 · {len(model_names)} 个模型（{preview}）" if model_names else "在线 · 0 个已拉取模型"
    return {
        "id": "ollama",
        "name": "Ollama 本地模型",
        "url": norm_url,
        "online": True,
        "status": "online",
        "models": model_names,
        "model_count": len(model_names),
        "detail": clean_text(detail, max_chars=MAX_TEXT_CHARS),
        "checked_at": checked_at,
    }


def probe_all_platforms(
    *,
    promise_url: str = DEFAULT_PROMISE_CORE_URL,
    campus_url: str = DEFAULT_CAMPUS_BRIDGE_URL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    existing_promise_snapshot: dict[str, Any] | None = None,
    probe_promise_live: bool = True,
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
) -> dict[str, Any]:
    """并发只读探测 3 路本机服务（任一离线静默返回 offline，不抛异常）。"""
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="ppn-hub-probe") as pool:
        f_promise = pool.submit(
            probe_promise_core,
            promise_url,
            existing_snapshot=existing_promise_snapshot,
            probe_live=probe_promise_live,
            connect_timeout_s=connect_timeout_s,
            read_timeout_s=read_timeout_s,
        )
        f_campus = pool.submit(
            probe_campus_bridge,
            campus_url,
            connect_timeout_s=connect_timeout_s,
            read_timeout_s=read_timeout_s,
        )
        f_ollama = pool.submit(
            probe_ollama,
            ollama_url,
            connect_timeout_s=connect_timeout_s,
            read_timeout_s=read_timeout_s,
        )
        promise_res = f_promise.result()
        campus_res = f_campus.result()
        ollama_res = f_ollama.result()

    services = [promise_res, campus_res, ollama_res]
    return {
        "promise_core": promise_res,
        "campus_bridge": campus_res,
        "ollama": ollama_res,
        "services": services,
        "online_count": sum(1 for s in services if s.get("online")),
        "total_count": len(services),
        "checked_at": _now_iso(),
    }


def validate_hub_link(url: str) -> str:
    """外链协议白名单校验：仅放行 https:// 与 http://127.0.0.1。"""
    return validate_external_url(url)


def sanitize_links(
    raw_links: Any,
    *,
    campus_bridge_url: str = DEFAULT_CAMPUS_BRIDGE_URL,
    include_local_audit: bool = True,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """清洗并按白名单过滤配置中的快捷链接，返回 (safe_links, rejected_links)。"""
    safe: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    items = clamp_list(raw_links, max_items=20)
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            rejected.append({"label": f"link_{idx}", "url": "", "reason": "invalid_entry"})
            continue
        lid = clean_text(entry.get("id") or f"link_{idx}", max_chars=40)
        label = clean_text(entry.get("label") or lid, max_chars=60)
        raw_url = str(entry.get("url") or "").strip()
        try:
            checked_url = validate_hub_link(raw_url)
        except UnsafeExternalUrlError as exc:
            rejected.append({
                "id": lid,
                "label": label,
                "url": clean_text(raw_url, max_chars=120),
                "reason": clean_text(str(exc), max_chars=120),
            })
            continue
        if checked_url in seen_urls:
            continue
        seen_urls.add(checked_url)
        safe.append({"id": lid, "label": label, "url": checked_url})

    if include_local_audit:
        audit_candidate = ""
        try:
            host, port = validate_loopback_base_url(campus_bridge_url)
            audit_host = "127.0.0.1" if host in ("127.0.0.1", "localhost") else host
            audit_candidate = validate_hub_link(f"http://{audit_host}:{port}/audit")
        except (UnsafeHostError, UnsafeExternalUrlError):
            audit_candidate = ""
        if audit_candidate and audit_candidate not in seen_urls:
            safe.append({
                "id": "campus_audit",
                "label": "本地稽核页 :7210/audit",
                "url": audit_candidate,
            })

    return safe, rejected
