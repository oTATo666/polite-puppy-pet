"""统一事件日志：record_event(R0/R1/R2, schema_version=1) + 业务窗口聚合。

隐私红线：拒绝在 meta 中写入超大正文或明显密钥字段（与日志脱敏同源）。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from app.core.db import write_tx

RISK_LEVELS = ("R0", "R1", "R2")
SCHEMA_VERSION = 1
MAX_META_VALUE_CHARS = 2000

_SECRET_KEY = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"authorization|auth[_-]?code|credential|smtp[_-]?pass|private[_-]?key)"
)


class EventValidationError(ValueError):
    pass


def _check_value(value: Any, trail: str) -> None:
    if isinstance(value, str):
        if len(value) > MAX_META_VALUE_CHARS:
            raise EventValidationError(
                f"meta 字段 {trail} 正文超长（{len(value)}>{MAX_META_VALUE_CHARS}），拒绝落盘"
            )
    elif isinstance(value, dict):
        _validate_meta(value, trail)
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _check_value(item, f"{trail}[{i}]")


def _validate_meta(meta: dict, trail: str = "$") -> None:
    for key, value in meta.items():
        if _SECRET_KEY.search(str(key)):
            raise EventValidationError(f"meta 含疑似密钥字段 '{key}'（位置 {trail}），拒绝落盘")
        _check_value(value, f"{trail}.{key}")


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        utc = value.astimezone(timezone.utc)
        return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"
    return str(value)


def record_event(
    conn: sqlite3.Connection,
    event_type: str,
    risk_level: str,
    source: str,
    meta: dict | None = None,
    *,
    ts: Any = None,
) -> int:
    if risk_level not in RISK_LEVELS:
        raise EventValidationError(f"risk_level 必须为 R0/R1/R2，实际 {risk_level!r}")
    if not event_type or not source:
        raise EventValidationError("event_type 与 source 不可为空")
    meta = meta or {}
    if not isinstance(meta, dict):
        raise EventValidationError("meta 必须是 JSON 对象")
    _validate_meta(meta)
    meta_json = json.dumps(meta, ensure_ascii=False)
    with write_tx(conn):
        if ts is not None:
            cur = conn.execute(
                "INSERT INTO events(schema_version,event_type,risk_level,source,ts,meta_json)"
                " VALUES(?,?,?,?,?,?)",
                (SCHEMA_VERSION, event_type, risk_level, source, _iso(ts), meta_json),
            )
        else:
            cur = conn.execute(
                "INSERT INTO events(schema_version,event_type,risk_level,source,meta_json)"
                " VALUES(1,?,?,?,?)",
                (event_type, risk_level, source, meta_json),
            )
    return int(cur.lastrowid)


def aggregate_window(
    conn: sqlite3.Connection,
    window_start: Any,
    window_end: Any,
    *,
    event_type: str | None = None,
) -> dict:
    """按 [window_start, window_end) 聚合事件计数（左闭右开）。"""
    start, end = _iso(window_start), _iso(window_end)
    query = "SELECT event_type, source, COUNT(*) AS n FROM events WHERE ts>=? AND ts<?"
    params: list[Any] = [start, end]
    if event_type is not None:
        query += " AND event_type=?"
        params.append(event_type)
    query += " GROUP BY event_type, source"
    by_type: dict[str, int] = {}
    by_source: dict[str, int] = {}
    total = 0
    for row in conn.execute(query, params):
        by_type[row["event_type"]] = by_type.get(row["event_type"], 0) + row["n"]
        by_source[row["source"]] = by_source.get(row["source"], 0) + row["n"]
        total += row["n"]
    return {
        "total": total,
        "by_type": by_type,
        "by_source": by_source,
        "window_start": start,
        "window_end": end,
    }