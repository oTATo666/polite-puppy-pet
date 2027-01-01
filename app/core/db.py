"""SQLite 连接（WAL/NORMAL/外键/busy_timeout）、BEGIN IMMEDIATE 短事务、
user_version 迁移（迁移前自动备份、失败回滚）。
"""
from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.core import paths

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_[A-Za-z0-9_\-]+\.sql$")
_MIGRATED_LOCK = threading.Lock()
_MIGRATED_SIGS: dict[str, tuple[int, int]] = {}


class MigrationError(RuntimeError):
    pass


def connect(db_file: Path | None = None) -> sqlite3.Connection:
    target = Path(db_file) if db_file else paths.db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-8000")
    conn.execute("PRAGMA mmap_size=67108864")
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _discover_migrations(migrations_dir: Path) -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    for file in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_NAME.match(file.name)
        if not match:
            raise MigrationError(f"迁移文件名不合规: {file.name}")
        found.append((int(match.group(1)), file))
    versions = [v for v, _ in found]
    if len(versions) != len(set(versions)):
        raise MigrationError(f"迁移版本号重复: {versions}")
    return sorted(found)


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT count(*) AS n FROM sqlite_master"
        " WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchone()
    return row["n"] > 0


def apply_migrations(
    conn: sqlite3.Connection, migrations_dir: Path | None = None
) -> int:
    directory = Path(migrations_dir) if migrations_dir else MIGRATIONS_DIR
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    pending = [(v, f) for v, f in _discover_migrations(directory) if v > current]
    if not pending:
        return current

    if _has_user_tables(conn):
        from app.core import backup

        db_file = Path(conn.execute("PRAGMA database_list").fetchone()[2])
        backup.create_snapshot(db_file, tag=f"pre-migrate-v{current}")

    for version, file in pending:
        statements = [
            s.strip() for s in file.read_text(encoding="utf-8").split(";") if s.strip()
        ]
        try:
            with write_tx(conn):
                for statement in statements:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version={version}")
        except sqlite3.Error as exc:
            raise MigrationError(
                f"迁移 {file.name} 失败已回滚（user_version 保持 {current}）: {exc}"
            ) from exc
        current = version
    return current


def init_db(db_file: Path | None = None) -> sqlite3.Connection:
    target = (Path(db_file) if db_file else paths.db_path()).resolve()
    key = str(target)
    existed_before = target.is_file()
    conn = connect(target)
    if existed_before:
        try:
            st = target.stat()
            sig = (int(st.st_ino), int(st.st_ctime_ns))
        except OSError:
            sig = None
        if sig is not None:
            with _MIGRATED_LOCK:
                if _MIGRATED_SIGS.get(key) == sig:
                    return conn
    apply_migrations(conn)
    try:
        st = target.stat()
        with _MIGRATED_LOCK:
            _MIGRATED_SIGS[key] = (int(st.st_ino), int(st.st_ctime_ns))
    except OSError:
        pass
    return conn