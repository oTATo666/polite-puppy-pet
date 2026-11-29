"""一致性备份：VACUUM INTO 快照（绝不直接复制运行中的 .db）、
保留策略（近 7 份日备 + 4 份周备）、restore_from_backup()。
"""
from __future__ import annotations

import re
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from app.core import paths

_SNAPSHOT_NAME = re.compile(
    r"^puppy_(\d{8})_(\d{6})(\d{6})_([A-Za-z0-9\-]+)\.db$"
)
_TAG = re.compile(r"^[A-Za-z0-9\-]+$")

DAILY_KEEP = 7
WEEKLY_KEEP = 4
SAFETY_KEEP_PER_TAG = 7
_SAFETY_TAG_PREFIX = "pre-"


class BackupError(RuntimeError):
    pass


def create_snapshot(
    db_file: Path | None = None,
    *,
    tag: str = "nightly",
    backups_dir: Path | None = None,
) -> Path:
    if not _TAG.match(tag):
        raise BackupError(f"非法备份 tag: {tag!r}")
    source = Path(db_file) if db_file else paths.db_path()
    if not source.exists():
        raise BackupError(f"数据库不存在: {source}")
    target_dir = Path(backups_dir) if backups_dir else paths.ensure_data_dir() / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    name = f"puppy_{now:%Y%m%d_%H%M%S}{now.microsecond:06d}_{tag}.db"
    target = target_dir / name

    conn = sqlite3.connect(source)
    try:
        conn.execute("VACUUM INTO ?", (str(target),))
    finally:
        conn.close()
    if tag.startswith(_SAFETY_TAG_PREFIX):
        # 安全快照（pre-restore/pre-migrate）是反悔点，不参与日/周保留，按 tag 单独限量
        same_tag = sorted(
            target_dir.glob(f"puppy_*_{tag}.db"),
            key=lambda p: p.name,
            reverse=True,
        )
        for old in same_tag[SAFETY_KEEP_PER_TAG:]:
            old.unlink()
    else:
        apply_retention(target_dir)
    return target


def _parse_snapshot(path: Path) -> datetime | None:
    match = _SNAPSHOT_NAME.match(path.name)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def apply_retention(
    backups_dir: Path, *, daily_keep: int = DAILY_KEEP, weekly_keep: int = WEEKLY_KEEP
) -> list[Path]:
    """保留最近 daily_keep 个自然日的每日最新一份 + 最近 weekly_keep 个 ISO 周的每周最新一份。"""
    entries: list[tuple[datetime, Path]] = []
    for file in Path(backups_dir).glob("puppy_*.db"):
        match = _SNAPSHOT_NAME.match(file.name)
        if match and match.group(4).startswith(_SAFETY_TAG_PREFIX):
            continue
        stamp = _parse_snapshot(file)
        if stamp is not None:
            entries.append((stamp, file))
    entries.sort(key=lambda item: item[0], reverse=True)

    keep: set[Path] = set()
    day_seen: dict[str, Path] = {}
    week_seen: dict[str, Path] = {}
    for stamp, file in entries:
        day_key = stamp.strftime("%Y-%m-%d")
        week_key = stamp.strftime("%G-W%V")
        day_seen.setdefault(day_key, file)
        week_seen.setdefault(week_key, file)
    keep.update(list(day_seen.values())[:daily_keep])
    keep.update(list(week_seen.values())[:weekly_keep])

    removed: list[Path] = []
    for _, file in entries:
        if file not in keep:
            file.unlink()
            removed.append(file)
    return removed


def restore_from_backup(
    backup_file: Path,
    db_file: Path | None = None,
    *,
    backups_dir: Path | None = None,
) -> Path:
    """用一致性快照覆盖目标库。调用前必须关闭所有到目标库的连接。

    覆盖前先把现状 VACUUM INTO 一份 pre-restore 快照以便反悔。
    """
    snapshot = Path(backup_file)
    if not snapshot.exists():
        raise BackupError(f"备份不存在: {snapshot}")
    target = Path(db_file) if db_file else paths.db_path()

    check = sqlite3.connect(snapshot)
    try:
        verdict = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if verdict != "ok":
        raise BackupError(f"备份完整性校验失败: {verdict}")

    if target.exists():
        create_snapshot(target, tag="pre-restore", backups_dir=backups_dir)
        target.unlink()
    for sidecar in (Path(str(target) + "-wal"), Path(str(target) + "-shm")):
        if sidecar.exists():
            sidecar.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snapshot, target)
    return target