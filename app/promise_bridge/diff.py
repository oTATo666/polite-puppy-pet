"""纯函数快照差分与去重：仅对真实状态跃迁产出分级事件，重复帧零冗余通知。"""
from __future__ import annotations

from dataclasses import dataclass

from app.promise_bridge.contract import Snapshot

LEVEL_L1 = "L1"  # 紧急/高风险（新 R2 审批、额度红灯）
LEVEL_L2 = "L2"  # 需关注（新 R1 审批、额度黄灯、任务失败）
LEVEL_L3 = "L3"  # 轻量信息（任务完成、连接恢复）

_SEVERITY_RANK = {"ok": 0, "green": 0, "normal": 0, "unknown": 0, "amber": 1, "warn": 1, "warning": 1, "red": 2, "critical": 2}


@dataclass(frozen=True)
class BridgeEvent:
    level: str
    kind: str
    dedupe_key: str
    title: str
    message: str


def diff_snapshots(prev: Snapshot | None, curr: Snapshot) -> list[BridgeEvent]:
    """纯函数：比较前后两帧 Snapshot，返回需要通知的事件列表（已按 dedupe_key 去重）。"""
    if not curr.online:
        return []
    if prev is None or not prev.online:
        # 首次上线仅对当前已有的待审批或红灯额度发出一次汇总提醒
        events: list[BridgeEvent] = []
        if curr.pending_cards:
            has_r2 = any(c.risk_label.upper() == "R2" for c in curr.pending_cards)
            events.append(
                BridgeEvent(
                    level=LEVEL_L1 if has_r2 else LEVEL_L2,
                    kind="approval_new",
                    dedupe_key="approval:initial:" + ",".join(sorted(c.confirm_id for c in curr.pending_cards)),
                    title="诺言有待审批事项",
                    message=f"当前 {len(curr.pending_cards)} 项待审批，请前往诺言工作台处理。",
                )
            )
        sev_rank = _SEVERITY_RANK.get(curr.quota.pill_severity, 0)
        if sev_rank >= 2:
            events.append(
                BridgeEvent(
                    level=LEVEL_L1,
                    kind="quota_alert",
                    dedupe_key=f"quota:{curr.quota.pill_severity}",
                    title="诺言额度告警",
                    message=f"额度状态：{curr.quota.pill_summary}",
                )
            )
        return events

    out: list[BridgeEvent] = []
    seen_keys: set[str] = set()

    def _add(ev: BridgeEvent) -> None:
        if ev.dedupe_key not in seen_keys:
            seen_keys.add(ev.dedupe_key)
            out.append(ev)

    # 1. 新增待审批卡片
    prev_ids = {c.confirm_id for c in prev.pending_cards}
    for card in curr.pending_cards:
        if card.confirm_id not in prev_ids:
            lvl = LEVEL_L1 if card.risk_label.upper() == "R2" else LEVEL_L2
            _add(
                BridgeEvent(
                    level=lvl,
                    kind="approval_new",
                    dedupe_key=f"approval:{card.confirm_id}",
                    title=f"诺言新待审批（{card.risk_label}）",
                    message=f"{card.action} · {card.target_display}",
                )
            )

    # 2. 额度严重度向上跃迁
    prev_sev = _SEVERITY_RANK.get(prev.quota.pill_severity, 0)
    curr_sev = _SEVERITY_RANK.get(curr.quota.pill_severity, 0)
    if curr_sev > prev_sev and curr_sev >= 1:
        _add(
            BridgeEvent(
                level=LEVEL_L1 if curr_sev >= 2 else LEVEL_L2,
                kind="quota_alert",
                dedupe_key=f"quota:{curr.quota.pill_severity}",
                title="诺言额度状态变化",
                message=f"额度变为：{curr.quota.pill_summary}",
            )
        )

    # 3. 任务进入失败或完成终态
    prev_tasks = {t.task_id: t.status for t in (*prev.active_tasks, *prev.recent_tasks)}
    for t in (*curr.active_tasks, *curr.recent_tasks):
        old_st = prev_tasks.get(t.task_id)
        if old_st == t.status:
            continue
        if t.status in ("failed", "error"):
            _add(
                BridgeEvent(
                    level=LEVEL_L2,
                    kind="task_failed",
                    dedupe_key=f"task:{t.task_id}:failed",
                    title="诺言任务失败",
                    message=f"任务失败：{t.title}",
                )
            )
        elif t.status in ("completed", "done", "success") and old_st is not None:
            _add(
                BridgeEvent(
                    level=LEVEL_L3,
                    kind="task_done",
                    dedupe_key=f"task:{t.task_id}:done",
                    title="诺言任务完成",
                    message=f"任务完成：{t.title}",
                )
            )

    return out
