"""自监控「死人开关」：scheduler_runs 记录 + 超 26 小时无成功日报告警。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from app.core.db import write_tx

SUCCESS_STATUSES = ("success",)
# 只有真实夜间运行才计入健康判定；dry_run / manual 等任何新模式都不得静音死人开关。
HEALTH_MODE = "nightly"


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def start_run(
    conn: sqlite3.Connection, *, mode: str = HEALTH_MODE, now: datetime | None = None
) -> int:
    with write_tx(conn):
        cur = conn.execute(
            "INSERT INTO scheduler_runs(started_at, status, mode) VALUES(?, 'running', ?)",
            (_now_iso(now), mode),
        )
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    *,
    error_code: str | None = None,
    duration_ms: int | None = None,
    now: datetime | None = None,
) -> None:
    with write_tx(conn):
        conn.execute(
            "UPDATE scheduler_runs SET finished_at=?, status=?, error_code=?, duration_ms=? WHERE id=?",
            (_now_iso(now), status, error_code, duration_ms, run_id),
        )


def check_health(
    conn: sqlite3.Connection, cfg: dict, *, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now()
    threshold = float(cfg.get("nightly", {}).get("health_alert_hours", 26))
    row = conn.execute(
        "SELECT finished_at FROM scheduler_runs"
        " WHERE mode=? AND status='success' AND finished_at IS NOT NULL"
        " ORDER BY finished_at DESC LIMIT 1",
        (HEALTH_MODE,),
    ).fetchone()
    if row is None:
        return {"alert": True, "hours_since_success": None, "last_success_at": None,
                "reason": "从未有成功日报"}
    try:
        last = datetime.fromisoformat(row["finished_at"])
    except ValueError:
        return {"alert": True, "hours_since_success": None, "last_success_at": row["finished_at"],
                "reason": "成功时间戳无法解析"}
    hours = (now - last).total_seconds() / 3600.0
    return {
        "alert": hours > threshold,
        "hours_since_success": round(hours, 2),
        "last_success_at": row["finished_at"],
        "reason": f"超过 {threshold} 小时无成功日报" if hours > threshold else "正常",
    }