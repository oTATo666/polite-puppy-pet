"""方向 C · 承诺入账（M5 内核第五块）。

对应 `commitments` 表：只存摘要/截止日/依据/置信度/message_id，**永不存邮件正文**。
去重键 = `(message_id, summary)`：同一封邮件重复扫描不会产生两条承诺。
"""
from __future__ import annotations

from typing import Any

from app.commitments.extract import Commitment
from app.core.db import write_tx

VALID_STATUS = ("candidate", "confirmed", "done", "dismissed")


def upsert(conn, c: Commitment) -> str:
    """写入一条承诺。已存在（同 message_id + 同 summary）则跳过，返回 'duplicate'。"""
    row = conn.execute(
        "SELECT id FROM commitments WHERE message_id=? AND summary=?",
        (c.message_id, c.summary),
    ).fetchone()
    if row:
        return "duplicate"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO commitments(summary, due_at, due_basis, source_date, confidence, message_id, status)"
            " VALUES(?,?,?,?,?,?,'candidate')",
            (c.summary, c.due_at, c.due_basis, c.source_date, c.confidence, c.message_id),
        )
    return "inserted"


def list_open(conn, *, now_iso: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """列出待处理承诺：未被 snooze 遮蔽、状态为 candidate/confirmed，按截止日升序（无日期排后）。"""
    sql = (
        "SELECT id, summary, due_at, due_basis, source_date, confidence, status, snooze_until"
        " FROM commitments"
        " WHERE status IN ('candidate','confirmed')"
        "   AND (snooze_until IS NULL OR snooze_until <= ?)"
        " ORDER BY (due_at IS NULL), due_at ASC, id ASC LIMIT ?"
    )
    rows = conn.execute(sql, (now_iso or "1970-01-01T00:00:00", limit)).fetchall()
    return [dict(r) for r in rows]


def set_status(conn, cid: int, status: str) -> int:
    if status not in VALID_STATUS:
        raise ValueError(f"非法状态：{status}")
    with write_tx(conn):
        cur = conn.execute("UPDATE commitments SET status=? WHERE id=?", (status, cid))
    return cur.rowcount


def snooze(conn, cid: int, until_iso: str) -> int:
    with write_tx(conn):
        cur = conn.execute("UPDATE commitments SET snooze_until=? WHERE id=?", (until_iso, cid))
    return cur.rowcount


def count_by_status(conn) -> dict[str, int]:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM commitments GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}
