"""诺言协议适配器：兼容 v1.5 / v3.0 响应体，未知版本宽容降级为 VERSION_UNKNOWN。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.assistant.collectors import base
from app.promise_bridge.contract import (
    ApprovalCard,
    QuotaInfo,
    Snapshot,
    TaskItem,
    clamp_list,
    clean_text,
)

VERSION_V15 = "v1.5"
VERSION_V30 = "v3.0"
VERSION_UNKNOWN = "VERSION_UNKNOWN"


def detect_protocol_version(health_payload: Any) -> str:
    """根据 /healthz 响应判断协议版本；缺失或未识别版本一律返回 VERSION_UNKNOWN。"""
    if not isinstance(health_payload, dict):
        return VERSION_UNKNOWN
    raw = str(
        health_payload.get("protocol_version")
        or health_payload.get("api_version")
        or health_payload.get("version")
        or ""
    ).strip().lower()
    if raw.startswith("3.") or raw.startswith("v3"):
        return VERSION_V30
    if raw.startswith("1.") or raw.startswith("v1") or raw.startswith("2.") or raw.startswith("v2"):
        return VERSION_V15
    return VERSION_UNKNOWN


def _parse_cards(raw_cards: Any) -> tuple[ApprovalCard, ...]:
    items = clamp_list(base.as_list(raw_cards, "cards", "items", "pending", "approvals"))
    out: list[ApprovalCard] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_target = item.get("target_path_or_command") or item.get("target") or item.get("summary") or ""
        desensitized = base.desensitize_target(str(raw_target))
        sha = clean_text(item.get("summary_sha256") or item.get("hash") or "", max_chars=64)[:8]
        out.append(
            ApprovalCard(
                confirm_id=clean_text(item.get("confirm_id") or item.get("id") or "unknown", max_chars=80),
                action=clean_text(item.get("action") or item.get("kind") or "未知动作"),
                target_display=clean_text(desensitized),
                risk_label=clean_text(item.get("risk_label") or item.get("risk") or "R2", max_chars=16),
                summary_sha256_8=sha,
                expires_at=clean_text(item.get("expires_at") or "", max_chars=64),
                status=clean_text(item.get("status") or "pending", max_chars=32),
            )
        )
    return tuple(out)


def _parse_quota(raw_quota: Any) -> QuotaInfo:
    if not isinstance(raw_quota, dict):
        return QuotaInfo()
    try:
        tokens = int(raw_quota.get("total_tokens_today") or raw_quota.get("tokens_today") or 0)
    except (TypeError, ValueError):
        tokens = 0
    try:
        cost = float(raw_quota.get("total_cost_usd_today") or raw_quota.get("cost_usd_today") or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    return QuotaInfo(
        pill_summary=clean_text(raw_quota.get("pill_summary") or raw_quota.get("summary") or "未知"),
        pill_severity=clean_text(raw_quota.get("pill_severity") or raw_quota.get("severity") or "unknown", max_chars=32).lower(),
        has_estimated=bool(raw_quota.get("has_estimated", False)),
        total_tokens_today=max(0, tokens),
        total_cost_usd_today=max(0.0, round(cost, 6)),
    )


def _parse_tasks(raw_list: Any) -> tuple[TaskItem, ...]:
    items = clamp_list(raw_list if isinstance(raw_list, list) else [])
    out: list[TaskItem] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        out.append(
            TaskItem(
                task_id=clean_text(item.get("task_id") or item.get("id") or f"task-{idx}", max_chars=80),
                title=clean_text(item.get("title") or item.get("name") or item.get("summary") or "未命名任务"),
                status=clean_text(item.get("status") or "unknown", max_chars=32).lower(),
                updated_at=clean_text(item.get("updated_at") or item.get("ts") or "", max_chars=64),
            )
        )
    return tuple(out)


def adapt_v15(
    *,
    health: Any,
    pending_cards: Any,
    quota: Any,
    tasks: Any,
    warnings: list[str] | None = None,
    protocol_version: str | None = None,
    now_iso: str | None = None,
) -> Snapshot:
    """将 v1.5（或未知版本宽容降级）多端点响应归一化为统一 Snapshot。"""
    ver = protocol_version or detect_protocol_version(health)
    warn_list = list(warnings or [])
    if ver == VERSION_UNKNOWN:
        warn_list.append("协议版本未识别（VERSION_UNKNOWN），已按宽容模式降级读取")
    active_raw = tasks.get("active_tasks") if isinstance(tasks, dict) else []
    recent_raw = tasks.get("recent_tasks") if isinstance(tasks, dict) else []
    return Snapshot(
        online=True,
        protocol_version=ver,
        fetched_at=now_iso or datetime.now().isoformat(timespec="seconds"),
        pending_cards=_parse_cards(pending_cards),
        quota=_parse_quota(quota),
        active_tasks=_parse_tasks(active_raw),
        recent_tasks=_parse_tasks(recent_raw),
        warnings=tuple(clean_text(w) for w in clamp_list(warn_list)),
    )


def adapt_v30(
    *,
    snapshot_payload: Any,
    warnings: list[str] | None = None,
    now_iso: str | None = None,
) -> Snapshot:
    """将 v3.0 聚合快照响应归一化为统一 Snapshot。"""
    warn_list = list(warnings or [])
    if not isinstance(snapshot_payload, dict):
        warn_list.append("v3.0 快照顶层非 JSON 对象，已降级为空态")
        return Snapshot(
            online=True,
            protocol_version=VERSION_V30,
            fetched_at=now_iso or datetime.now().isoformat(timespec="seconds"),
            warnings=tuple(clean_text(w) for w in warn_list),
        )
    tasks_sec = snapshot_payload.get("tasks") if isinstance(snapshot_payload.get("tasks"), dict) else {}
    return Snapshot(
        online=True,
        protocol_version=VERSION_V30,
        fetched_at=now_iso or datetime.now().isoformat(timespec="seconds"),
        pending_cards=_parse_cards(snapshot_payload.get("approvals") or snapshot_payload.get("pending_cards") or []),
        quota=_parse_quota(snapshot_payload.get("quota") or {}),
        active_tasks=_parse_tasks(tasks_sec.get("active") or tasks_sec.get("active_tasks") or []),
        recent_tasks=_parse_tasks(tasks_sec.get("recent") or tasks_sec.get("recent_tasks") or []),
        warnings=tuple(clean_text(w) for w in clamp_list(warn_list)),
    )
