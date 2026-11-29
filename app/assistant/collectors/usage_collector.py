"""小狗使用统计采集：窗口内本地/云端调用次数、回落次数、平均延迟（无事件 has_data=False）。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.assistant.events import _iso

USAGE_EVENT_TYPE = "usage.call"


def summarize(conn: sqlite3.Connection, window_start: Any, window_end: Any) -> dict:
    start, end = _iso(window_start), _iso(window_end)
    rows = conn.execute(
        "SELECT meta_json FROM events WHERE event_type=? AND ts>=? AND ts<?",
        (USAGE_EVENT_TYPE, start, end),
    ).fetchall()
    local = cloud = fallback = 0
    latency_sum = 0.0
    latency_n = 0
    for row in rows:
        try:
            meta = json.loads(row["meta_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(meta, dict):
            continue
        route = meta.get("route")
        if route == "local":
            local += 1
        elif route == "cloud":
            cloud += 1
        if meta.get("fallback"):
            fallback += 1
        latency = meta.get("latency_ms")
        if isinstance(latency, (int, float)):
            latency_sum += float(latency)
            latency_n += 1
    total = local + cloud
    return {
        "has_data": total > 0,
        "local_count": local,
        "cloud_count": cloud,
        "fallback_count": fallback,
        "total_calls": total,
        "avg_latency_ms": round(latency_sum / latency_n, 2) if latency_n else None,
    }