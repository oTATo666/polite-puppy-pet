"""M4 内核第二/三块：引用检查（fail-closed）与事务化归档（可 100% 还原）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.archaeology import ledger, references


# ---------------- 引用检查 ----------------

def test_text_provider_finds_hardcoded_path(tmp_path):
    target = tmp_path / "dist" / "app_v29"
    target.mkdir(parents=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run.py").write_text('EXE = r"%s"' % target, encoding="utf-8")
    (scripts / "other.py").write_text("print('nothing')", encoding="utf-8")

    res = references.check(target, [references.text_reference_provider([scripts])])
    assert res.blocked is True
    assert any("run.py" in h.source for h in res.hits)
    assert not any("other.py" in h.source for h in res.hits)


def test_text_provider_skips_heavy_dirs(tmp_path):
    target = tmp_path / "dist" / "app_v29"
    target.mkdir(parents=True)
    venv = tmp_path / "scripts" / ".venv"
    venv.mkdir(parents=True)
    (venv / "hooked.py").write_text(str(target), encoding="utf-8")
    res = references.check(target, [references.text_reference_provider([tmp_path / "scripts"])])
    assert res.hits == []


def test_lnk_provider_blocks(tmp_path):
    target = tmp_path / "old_app"
    target.mkdir()
    res = references.check(target, [references.lnk_provider([target])])
    assert res.blocked is True and "lnk" in res.reasons[0]


def test_process_provider_blocks(tmp_path):
    target = tmp_path / "old_app" / "app.exe"
    target.parent.mkdir()
    target.write_text("x", encoding="utf-8")
    res = references.check(target, [references.process_provider([target])])
    assert res.blocked is True


def test_clean_target_is_not_blocked(tmp_path):
    target = tmp_path / "clean"
    target.mkdir()
    res = references.check(target, [references.lnk_provider([]), references.text_reference_provider([tmp_path])])
    assert res.blocked is False and res.hits == []


def test_provider_failure_is_fail_closed(tmp_path):
    def boom(_t):
        raise OSError("扫描失败")
    res = references.check(tmp_path, [boom])
    assert res.blocked is True, "检查器自身出错必须按有引用处理，不能默认放行"
    assert any(h.kind == "error" for h in res.hits)


# ---------------- 事务化归档 ----------------

def _mk(p: Path, text="x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_stage_rejects_missing_source(tmp_path):
    tx = ledger.ArchiveTransaction()
    with pytest.raises(ledger.ArchiveError):
        tx.stage(tmp_path / "nope", tmp_path / "arch" / "nope")


def test_stage_rejects_existing_target(tmp_path):
    src = tmp_path / "a.txt"
    _mk(src)
    dst = tmp_path / "arch" / "a.txt"
    _mk(dst)
    tx = ledger.ArchiveTransaction()
    with pytest.raises(ledger.ArchiveError):
        tx.stage(src, dst)


def test_stage_rejects_nested_pair(tmp_path):
    parent = tmp_path / "proj"
    _mk(parent / "inner.txt")
    tx = ledger.ArchiveTransaction()
    tx.stage(parent, tmp_path / "arch" / "proj")
    with pytest.raises(ledger.ArchiveError):
        tx.stage(parent / "inner.txt", tmp_path / "arch" / "inner.txt")


def test_commit_moves_and_records(tmp_path):
    a = tmp_path / "src" / "a.txt"
    _mk(a, "A")
    b = tmp_path / "src" / "sub" / "b.txt"
    _mk(b, "B")
    tx = ledger.ArchiveTransaction()
    tx.stage(a, tmp_path / "arch" / "a.txt")
    tx.stage(b, tmp_path / "arch" / "sub" / "b.txt")
    entries = tx.commit()
    assert all(e.status == "moved" for e in entries)
    assert (tmp_path / "arch" / "a.txt").read_text(encoding="utf-8") == "A"
    assert not a.exists()


def test_failure_midway_rolls_back_everything(tmp_path):
    """第二个目标父级被普通文件占位 → 必须整批回滚，第一个已移动的文件要还原。"""
    a = tmp_path / "src" / "a.txt"
    _mk(a, "A")
    b = tmp_path / "src" / "b.txt"
    _mk(b, "B")
    blocker = tmp_path / "arch" / "blocker"
    _mk(blocker)

    tx = ledger.ArchiveTransaction()
    tx.stage(a, tmp_path / "arch" / "ok" / "a.txt")
    tx.stage(b, blocker / "b.txt")
    with pytest.raises(ledger.ArchiveError):
        tx.commit()
    assert a.exists() and b.exists(), "回滚后源文件必须全部回到原位"
    assert tx.verify_restored() is True


def test_restore_after_commit_brings_back(tmp_path):
    a = tmp_path / "src" / "a.txt"
    _mk(a, "A")
    tx = ledger.ArchiveTransaction()
    tx.stage(a, tmp_path / "arch" / "a.txt")
    entries = tx.commit()
    assert not a.exists()
    n = ledger.ArchiveTransaction.restore(entries)
    assert n == 1 and a.read_text(encoding="utf-8") == "A"


def test_cross_volume_blocked_by_default(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    _mk(a)
    tx = ledger.ArchiveTransaction()
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    with pytest.raises(ledger.CrossVolumeError):
        tx.stage(a, tmp_path / "arch" / "a.txt")


def test_cross_volume_allowed_when_explicit(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    _mk(a)
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(a, tmp_path / "arch" / "a.txt")
    assert len(tx.commit()) == 1


def test_directory_move_roundtrip(tmp_path):
    d = tmp_path / "proj_v29"
    _mk(d / "x" / "y.txt", "Y")
    tx = ledger.ArchiveTransaction()
    tx.stage(d, tmp_path / "arch" / "proj" / "v29")
    tx.commit()
    assert (tmp_path / "arch" / "proj" / "v29" / "x" / "y.txt").exists()
    ledger.ArchiveTransaction.restore(tx.entries)
    assert (d / "x" / "y.txt").read_text(encoding="utf-8") == "Y"


def test_plan_moves_builds_layout(tmp_path):
    src = tmp_path / "proj_v29"
    plan = ledger.plan_moves([(src, "puppy")], tmp_path / "archive", version_tag="v29")
    assert plan[0][1] == tmp_path / "archive" / "puppy" / "v29" / "proj_v29"
