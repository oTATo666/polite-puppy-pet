"""M4 内核第四/五块：归档候选判定（§6 规则）与账本落库（含路径脱敏）。"""
from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from app.archaeology import ledger, policy, store
from app.core import db


# ---------------- 候选判定 ----------------

def _c(name, trusted=False, age=0, ref=False):
    return policy.Candidate.from_name(name, is_trusted=trusted, age_days=age, referenced=ref)


def test_empty_input_returns_empty():
    assert policy.decide([]) == []


def test_newest_trusted_becomes_current():
    ds = policy.decide([_c("app_v28.zip", True, 90), _c("app_v29.zip", True, 10)])
    roles = {d.id: d.role for d in ds}
    assert roles["app_v29.zip"] == policy.ROLE_CURRENT
    assert roles["app_v28.zip"] == policy.ROLE_ROLLBACK, "上一个可信版本应留作回退点"


def test_older_trusted_over_30_days_is_archivable():
    ds = policy.decide([
        _c("app_v27.zip", True, 120),
        _c("app_v28.zip", True, 60),
        _c("app_v29.zip", True, 5),
    ])
    roles = {d.id: d.role for d in ds}
    assert roles["app_v29.zip"] == policy.ROLE_CURRENT
    assert roles["app_v28.zip"] == policy.ROLE_ROLLBACK
    assert roles["app_v27.zip"] == policy.ROLE_ARCHIVABLE


def test_too_recent_is_kept_with_reason():
    ds = policy.decide([
        _c("app_v30.zip", True, 1),
        _c("app_v29.zip", True, 2),
        _c("app_v20.zip", True, 12),
    ])
    d = next(x for x in ds if x.id == "app_v20.zip")
    assert d.role == policy.ROLE_KEEP
    assert any("未满 30 天" in r for r in d.reasons)


def test_rollback_point_ignores_age():
    """回退点看的是"上一个可信版本"，与天数无关——两天前的版也能当回退点。"""
    ds = policy.decide([_c("app_v30.zip", True, 1), _c("app_v29.zip", True, 2)])
    assert next(x for x in ds if x.id == "app_v29.zip").role == policy.ROLE_ROLLBACK


def test_referenced_is_blocked_even_if_old():
    ds = policy.decide([
        _c("app_v30.zip", True, 1),
        _c("app_v29.zip", True, 10),
        _c("app_v26.zip", True, 300, ref=True),
    ])
    d = next(x for x in ds if x.id == "app_v26.zip")
    assert d.role == policy.ROLE_BLOCKED
    assert any("引用" in r for r in d.reasons)


def test_untrusted_is_never_archivable():
    ds = policy.decide([_c("app_v29.zip", True, 1), _c("app_v20.zip", False, 300)])
    d = next(x for x in ds if x.id == "app_v20.zip")
    assert d.role == policy.ROLE_KEEP
    assert any("可信" in r for r in d.reasons)


def test_no_trusted_means_nothing_is_current():
    ds = policy.decide([_c("app_v1.zip", False, 100), _c("app_v2.zip", False, 50)])
    assert all(d.role == policy.ROLE_KEEP for d in ds)


def test_summarise_groups_by_role():
    ds = policy.decide([
        _c("app_v27.zip", True, 120),
        _c("app_v28.zip", True, 60),
        _c("app_v29.zip", True, 5),
    ])
    s = policy.summarise(ds)
    assert s[policy.ROLE_CURRENT] == ["app_v29.zip"]
    assert s[policy.ROLE_ARCHIVABLE] == ["app_v27.zip"]


# ---------------- 账本落库 ----------------

@pytest.fixture()
def conn(tmp_path):
    c = db.init_db(tmp_path / "t.db")
    yield c
    c.close()


def _mk(path: Path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_tail2_keeps_only_last_two_segments():
    assert store.tail2(r"E:\a\b\c\d") == "c/d"
    assert store.tail2(r"E:\a\b\c\d\\") == "c/d"
    assert store.tail2(r"E:\v29.zip") == "v29.zip"
    assert store.tail2(r"\\?\E:\v29.zip") == "v29.zip"
    assert store.tail2(r"\\192.168.1.10\share\proj\v29") == "proj/v29"
    assert store.tail2(r"\\server\share\v29.zip") == "v29.zip"
    assert store.tail2("/x/y") == "x/y"
    assert store.tail2("//x/y") == "x/y"
    assert store.tail2("//x/y/z") == "y/z"
    assert store.tail2(PurePosixPath("//x/y")) == "x/y"
    assert store.tail2("single") == "single"


def test_tree_hash_stable_and_sensitive(tmp_path):
    d = tmp_path / "proj"
    _mk(d / "a.txt", "A")
    h1 = store.tree_manifest_hash(d)
    assert h1 == store.tree_manifest_hash(d), "同一棵树指纹应稳定"
    _mk(d / "a.txt", "AA")
    assert store.tree_manifest_hash(d) != h1, "内容变了指纹必须变"


def test_record_batch_writes_rows(tmp_path, conn):
    a = tmp_path / "src" / "a.txt"
    _mk(a)
    tx = ledger.ArchiveTransaction()
    tx.stage(a, tmp_path / "arch" / "a.txt")
    n = store.record_batch(conn, "B1", tx.entries)
    assert n == 1
    rows = store.fetch_batch(conn, "B1")
    assert rows[0]["kind"] == "file"
    assert rows[0]["src_tail"] == "src/a.txt"
    assert rows[0]["status"] == "planned", "未执行前应记为 planned"


def test_mark_batch_advances_status(tmp_path, conn):
    a = tmp_path / "src" / "a.txt"
    _mk(a)
    tx = ledger.ArchiveTransaction()
    tx.stage(a, tmp_path / "arch" / "a.txt")
    store.record_batch(conn, "B2", tx.entries)
    assert store.mark_batch(conn, "B2", "moved") == 1
    assert store.fetch_batch(conn, "B2")[0]["status"] == "moved"


def test_invalid_status_rejected(conn, tmp_path):
    with pytest.raises(ValueError):
        store.mark_batch(conn, "B3", "done")


def test_recent_batches_order(tmp_path, conn):
    for name in ("B1", "B2", "B3"):
        p = tmp_path / name / "f.txt"
        _mk(p)
        tx = ledger.ArchiveTransaction()
        tx.stage(p, tmp_path / "arch" / name / "f.txt")
        store.record_batch(conn, name, tx.entries)
    assert store.recent_batches(conn, 2) == ["B3", "B2"]


def test_ledger_rejects_missing_table_gracefully(tmp_path):
    """未初始化的库应明确报 sqlite3 错误，而不是静默成功。"""
    import sqlite3
    raw = sqlite3.connect(tmp_path / "empty.db")
    raw.row_factory = sqlite3.Row
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.recent_batches(raw)
    finally:
        raw.close()
