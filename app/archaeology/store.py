"""方向 B · 归档账本落库（M4 内核第五块）。

把 `ledger.ArchiveTransaction` 的执行结果写进 `archive_ledger` 表，
支持按批次查询与"一键还原"所需的条目重建。

红线：路径只存**最后两级**（`src_tail` / `dst_tail`），不落全路径。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from app.core.db import write_tx

VALID_STATUS = ("planned", "moved", "rolled_back", "restored", "failed")


def tail2(path: Path | str) -> str:
    """只保留最后两级路径，用于账本展示（避免落全路径）。"""
    raw = str(path)
    posix_path = isinstance(path, PurePosixPath) and not isinstance(path, PureWindowsPath)
    use_windows = not posix_path and (isinstance(path, Path) or "\\" in raw or raw.startswith("//?/") or (len(raw) > 1 and raw[1] == ":"))
    parsed = PureWindowsPath(raw) if use_windows else PurePosixPath(raw)
    parts = [part for part in parsed.parts if part and part != parsed.anchor]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def tree_manifest_hash(path: Path | str) -> str:
    """对目录/文件算一个结构指纹：相对路径 + 大小 + mtime，排序后 SHA-256。

    用途：同一棵树在移动前后指纹应一致——可用于验证"移动没有改内容"。
    """
    p = Path(path)
    if not p.exists():
        return ""
    h = hashlib.sha256()
    if p.is_file():
        st = p.stat()
        h.update(f"{p.name}|{st.st_size}|{int(st.st_mtime)}".encode())
        return h.hexdigest()
    for f in sorted(p.rglob("*")):
        if f.is_file():
            st = f.stat()
            h.update(f"{f.relative_to(p).as_posix()}|{st.st_size}|{int(st.st_mtime)}".encode())
    return h.hexdigest()


def newest_mtime_iso(path: Path | str) -> str | None:
    """取目录内最新 mtime（目录本身 mtime 在移动后会变，不可靠）。"""
    p = Path(path)
    if not p.exists():
        return None
    if p.is_file():
        return datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
    times = [f.stat().st_mtime for f in p.rglob("*") if f.is_file()]
    if not times:
        return datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
    return datetime.fromtimestamp(max(times)).isoformat(timespec="seconds")


def record_batch(conn, batch_id: str, entries, *, status: str = "planned") -> int:
    """把一批 Entry 写入账本，返回写入行数。"""
    if status not in VALID_STATUS:
        raise ValueError(f"非法状态：{status}")
    rows = 0
    with write_tx(conn):
        for e in entries:
            conn.execute(
                "INSERT INTO archive_ledger(batch_id, kind, src_tail, dst_tail, src_mtime, tree_manifest_hash, status)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    batch_id,
                    "dir" if getattr(e, "is_dir", False) else "file",
                    tail2(e.src),
                    tail2(e.dst),
                    newest_mtime_iso(e.src),
                    tree_manifest_hash(e.src),
                    getattr(e, "status", status) if getattr(e, "status", "") in VALID_STATUS else status,
                ),
            )
            rows += 1
    return rows


def mark_batch(conn, batch_id: str, status: str) -> int:
    """把整批条目的状态推进到 status（moved / rolled_back / restored / failed）。"""
    if status not in VALID_STATUS:
        raise ValueError(f"非法状态：{status}")
    with write_tx(conn):
        cur = conn.execute("UPDATE archive_ledger SET status=? WHERE batch_id=?", (status, batch_id))
    return cur.rowcount


def fetch_batch(conn, batch_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, batch_id, kind, src_tail, dst_tail, src_mtime, tree_manifest_hash, status, created_at"
        " FROM archive_ledger WHERE batch_id=? ORDER BY id",
        (batch_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def recent_batches(conn, limit: int = 10) -> list[str]:
    rows = conn.execute(
        "SELECT batch_id, MAX(id) AS last_id FROM archive_ledger GROUP BY batch_id"
        " ORDER BY last_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [r["batch_id"] for r in rows]
