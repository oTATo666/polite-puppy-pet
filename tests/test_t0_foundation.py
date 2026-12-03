"""T0 底座验收测试：路径/配置/并发/备份还原/迁移回滚 + 红线补充。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.core import backup, config, db, logging_setup, paths

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path, monkeypatch):
    data_dir = tmp_path / "user_data"
    monkeypatch.setenv(paths.ENV_VAR, str(data_dir))
    return data_dir


# ---------- ① 环境变量覆盖 user_data 路径 ----------

def test_env_var_overrides_data_dir(isolated_data_dir):
    resolved = paths.ensure_data_dir()
    assert resolved == isolated_data_dir.resolve()
    for name in paths.SUBDIRS:
        assert (resolved / name).is_dir()


def test_env_var_beats_existing_sibling(monkeypatch, tmp_path):
    sibling = paths.program_root().parent / "user_data"
    created = not sibling.exists()
    if created:
        sibling.mkdir()
    try:
        assert paths.resolve_data_dir() == Path(os.environ[paths.ENV_VAR]).resolve()
        monkeypatch.delenv(paths.ENV_VAR)
        assert paths.resolve_data_dir() == sibling.resolve()
    finally:
        if created:
            sibling.rmdir()


def test_internal_dir_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv(paths.ENV_VAR, str(tmp_path / "_internal" / "user_data"))
    with pytest.raises(paths.UnsafeDataDirError):
        paths.ensure_data_dir()


# ---------- ② config.json 原子写入与 .bak ----------

def test_config_atomic_save_and_bak(isolated_data_dir):
    cfg_file = paths.config_path(isolated_data_dir)
    cfg = config.default_config()
    config.save_config(cfg_file, cfg)
    assert cfg_file.exists()
    assert not cfg_file.with_name("config.json.bak").exists()
    assert not cfg_file.with_name("config.json.tmp").exists()

    first_raw = cfg_file.read_text(encoding="utf-8")
    cfg["nightly"]["time"] = "22:00"
    config.save_config(cfg_file, cfg)

    bak = cfg_file.with_name("config.json.bak")
    assert bak.exists()
    assert bak.read_text(encoding="utf-8") == first_raw
    assert not cfg_file.with_name("config.json.tmp").exists()
    loaded = config.load_config(cfg_file)
    assert loaded["nightly"]["time"] == "22:00"
    assert loaded["promise"]["trust_env"] is False
    assert loaded["skin"]["active_pack"] == "chibi_desk_v4"


def test_defaults_match_spec():
    cfg = config.default_config()
    assert cfg["schema_version"] == 1
    expected_promise_base = {
        "base_url": "http://127.0.0.1:7100",
        "trust_env": False,
        "connect_timeout_s": 1.5,
        "read_timeout_s": 3.0,
        "total_budget_s": 10,
        "enabled": False,
        "web_url": "https://37nbt48zmo8efo7jnqv.traesite.cn/",
    }
    for k, v in expected_promise_base.items():
        assert cfg["promise"][k] == v
    for entry in ("node_modules", ".venv", "voice-clone-env", "_internal", ".git"):
        assert entry in cfg["scan"]["ignore"]
    assert cfg["scan"]["max_files_per_dir"] == 20000
    assert cfg["scan"]["timeout_s"] == 5
    assert cfg["nightly"]["lease_minutes"] == 20
    assert cfg["nightly"]["max_send_retries"] == 3
    assert cfg["nightly"]["health_alert_hours"] == 26
    assert cfg["verify"]["max_members"] == 50000
    assert cfg["verify"]["max_compression_ratio"] == 200
    assert cfg["verify"]["timeout_s"] == 120
    assert cfg["verify"]["max_nesting_depth"] == 2
    assert cfg["skin"]["auto_bg_remove_model"] == "isnet-anime"


# ---------- ③ 注入收件人字段必须拒绝 ----------

@pytest.mark.parametrize(
    "payload",
    [
        {"mail": {"recipient": "someone@example.com"}},
        {"mail": {"to_email": "someone@example.com"}},
        {"recipient": "someone@example.com"},
        {"mail": {"smtp_host": "smtp.example.com", "cc": ["a@example.com"]}},
        {"report": {"nested": [{"bcc": "a@example.com"}]}},
        {"mail": {"To_Email": "someone@example.com"}},
        {"mail": {"recipients": ["a@example.com"]}},
    ],
)
def test_recipient_field_rejected_on_load(isolated_data_dir, payload):
    cfg_file = paths.config_path(isolated_data_dir)
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(config.ConfigRecipientError):
        config.load_config(cfg_file)


def test_recipient_field_rejected_on_save(isolated_data_dir):
    cfg = config.default_config()
    cfg["mail"]["recipient"] = "someone@example.com"
    with pytest.raises(config.ConfigRecipientError):
        config.save_config(paths.config_path(isolated_data_dir), cfg)


def test_clean_mail_config_allowed(isolated_data_dir):
    cfg_file = paths.config_path(isolated_data_dir)
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        json.dumps({"mail": {"enabled": True, "smtp_host": "smtp.example.com"}}),
        encoding="utf-8",
    )
    cfg = config.load_config(cfg_file)
    assert cfg["mail"]["enabled"] is True


# ---------- ④ 两线程并发写 SQLite 无死锁 ----------

def test_concurrent_writers_no_deadlock(isolated_data_dir):
    conn = db.init_db()
    conn.close()
    db_file = paths.db_path(isolated_data_dir)
    per_thread = 60
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def writer(tag: str) -> None:
        try:
            own = db.connect(db_file)
            barrier.wait(timeout=10)
            for i in range(per_thread):
                with db.write_tx(own):
                    own.execute(
                        "INSERT INTO events(event_type, risk_level, source, meta_json)"
                        " VALUES (?, 'R0', ?, '{}')",
                        (f"t0_test_{tag}", tag),
                    )
            own.close()
        except BaseException as exc:  # noqa: BLE001 - 记录后断言
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(tag,)) for tag in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads), "并发写线程未在限时内完成（疑似死锁）"
    assert errors == []

    check = db.connect(db_file)
    try:
        total = check.execute(
            "SELECT count(*) FROM events WHERE event_type LIKE 't0_test_%'"
        ).fetchone()[0]
        assert total == per_thread * 2
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert check.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert check.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        check.close()


# ---------- ⑤ 运行中备份后还原数据完全一致 ----------

def _dump(conn):
    return list(conn.execute("SELECT * FROM events ORDER BY id"))


def test_backup_restore_roundtrip(isolated_data_dir):
    conn = db.init_db()
    backups_dir = paths.ensure_data_dir(isolated_data_dir) / "backups"
    with db.write_tx(conn):
        for i in range(5):
            conn.execute(
                "INSERT INTO events(event_type, risk_level, source) VALUES ('before', 'R0', 't0')"
            )
    expected = [tuple(row) for row in _dump(conn)]

    snapshot = backup.create_snapshot(paths.db_path(isolated_data_dir), tag="nightly",
                                      backups_dir=backups_dir)
    assert snapshot.exists()

    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO events(event_type, risk_level, source) VALUES ('after', 'R1', 't0')"
        )
    assert len(_dump(conn)) == 6
    conn.close()

    backup.restore_from_backup(snapshot, paths.db_path(isolated_data_dir),
                               backups_dir=backups_dir)
    restored = db.connect(paths.db_path(isolated_data_dir))
    try:
        assert [tuple(row) for row in _dump(restored)] == expected
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        restored.close()
    assert list(backups_dir.glob("puppy_*_pre-restore.db")), "还原前应留 pre-restore 快照"


def test_retention_keeps_7_daily_4_weekly(tmp_path):
    from datetime import datetime, timedelta

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    base = datetime(2026, 11, 29, 23, 30, 0)
    made = []
    for days_ago in range(30):
        stamp = base - timedelta(days=days_ago)
        name = f"puppy_{stamp:%Y%m%d_%H%M%S}000000_nightly.db"
        file = backups_dir / name
        file.write_bytes(b"placeholder")
        made.append(file)
    backup.apply_retention(backups_dir)
    survivors = {f.name for f in backups_dir.glob("puppy_*.db")}
    assert len(survivors) <= 7 + 4
    assert made[0].name in survivors  # 最新一份必留
    assert made[-1].name not in survivors  # 30 天前必删


# ---------- ⑥ 迁移失败自动回滚 ----------

def test_migration_failure_rolls_back(isolated_data_dir, tmp_path):
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_init.sql").write_text(
        "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);", encoding="utf-8"
    )
    db_file = paths.db_path(isolated_data_dir)
    conn = db.connect(db_file)
    assert db.apply_migrations(conn, mig_dir) == 1
    with db.write_tx(conn):
        conn.execute("INSERT INTO meta VALUES ('keep', 'me')")

    (mig_dir / "0002_bad.sql").write_text(
        "CREATE TABLE t2 (id INTEGER PRIMARY KEY);\nTHIS IS NOT SQL;",
        encoding="utf-8",
    )
    with pytest.raises(db.MigrationError):
        db.apply_migrations(conn, mig_dir)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='t2'"
    ).fetchone()[0] == 0
    assert conn.execute("SELECT v FROM meta WHERE k='keep'").fetchone()[0] == "me"

    (mig_dir / "0002_bad.sql").write_text(
        "CREATE TABLE t2 (id INTEGER PRIMARY KEY); INSERT INTO t2 VALUES (1);",
        encoding="utf-8",
    )
    assert db.apply_migrations(conn, mig_dir) == 2
    assert conn.execute("SELECT count(*) FROM t2").fetchone()[0] == 1
    assert conn.execute("SELECT v FROM meta WHERE k='keep'").fetchone()[0] == "me"
    conn.close()

    pre_backups = list(
        (paths.ensure_data_dir(isolated_data_dir) / "backups").glob("puppy_*_pre-migrate-v1.db")
    )
    assert pre_backups, "已有数据的库迁移前应自动备份"


def test_init_db_creates_all_t0_tables(isolated_data_dir):
    conn = db.init_db()
    try:
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        expected = {
            "events", "scheduler_runs", "daily_reports", "package_verifications",
            "archive_ledger", "commitments", "mail_cursor",
        }
        assert expected <= names
        expected_version = len(list(db.MIGRATIONS_DIR.glob("*.sql")))
        assert conn.execute("PRAGMA user_version").fetchone()[0] == expected_version
    finally:
        conn.close()


# ---------- 红线补充：日志脱敏 / safety.py 冻结 / CLI ----------

def test_logging_redacts_secrets(isolated_data_dir):
    logger = logging_setup.setup_logging(isolated_data_dir)
    logger.info("login password=SuperSecret123 ok")
    logger.info("key sk-abcdefgh12345678XYZ should mask")
    logger.info("授权码: abcd1234efgh5678")
    logger.info("header Bearer abcdef1234567890ABCDEF")
    logger.info("arg=%s", "token=zzzz1111yyyy2222")
    for handler in logger.handlers:
        handler.flush()
    text = (paths.ensure_data_dir(isolated_data_dir) / "logs" / "puppy.log").read_text(
        encoding="utf-8"
    )
    for secret in (
        "SuperSecret123", "sk-abcdefgh12345678XYZ", "abcd1234efgh5678",
        "abcdef1234567890ABCDEF", "zzzz1111yyyy2222",
    ):
        assert secret not in text
    assert "***" in text
    handler = logger.handlers[0]
    assert handler.maxBytes == 2 * 1024 * 1024
    assert handler.backupCount == 7


def test_safety_py_frozen_sha():
    data = (REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()
    assert hashlib.sha256(data).hexdigest() == FROZEN_SAFETY_SHA
    manifest = json.loads((REPO_ROOT / "FROZEN_SHA256.json").read_text(encoding="utf-8"))
    entry = manifest["frozen_files"][0]
    assert entry["sha256"] == FROZEN_SAFETY_SHA
    assert entry["size_bytes"] == len(data)


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.main", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_cli_version():
    result = _run_cli("--version")
    assert result.returncode == 0
    assert "PolitePuppyNext" in result.stdout


def test_cli_check_config_ok_and_recipient_fail(isolated_data_dir):
    ok = _run_cli("--check-config")
    assert ok.returncode == 0
    assert "[check-config] OK" in ok.stdout

    cfg_file = paths.config_path(isolated_data_dir)
    cfg_file.write_text(
        json.dumps({"mail": {"recipient": "x@example.com"}}), encoding="utf-8"
    )
    bad = _run_cli("--check-config")
    assert bad.returncode == 1
    assert "FAIL" in bad.stdout
    assert "x@example.com" not in bad.stdout


def test_cli_nightly_dry_run_idempotent(isolated_data_dir):
    first = _run_cli("--nightly", "--dry-run")
    assert first.returncode == 0
    assert "[nightly dry-run] OK" in first.stdout
    assert paths.db_path(isolated_data_dir).exists()
    second = _run_cli("--nightly", "--dry-run")
    assert second.returncode == 0
    conn = db.connect(paths.db_path(isolated_data_dir))
    try:
        assert conn.execute("SELECT count(*) FROM daily_reports").fetchone()[0] == 0
    finally:
        conn.close()