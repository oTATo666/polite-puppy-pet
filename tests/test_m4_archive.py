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


def test_stage_rejects_duplicate_target(tmp_path):
    src_a = tmp_path / "dir_a" / "polite_puppy_v29.zip"
    src_b = tmp_path / "dir_b" / "polite_puppy_v29.zip"
    _mk(src_a, "A")
    _mk(src_b, "B")
    moves = ledger.plan_moves(
        [(src_a, "polite_puppy"), (src_b, "polite_puppy")],
        tmp_path / "archive",
        version_tag="v29",
    )
    tx = ledger.ArchiveTransaction()
    tx.stage(*moves[0])
    with pytest.raises(ledger.ArchiveError, match="重复归档目标"):
        tx.stage(*moves[1])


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


def test_cross_volume_file_move_does_not_use_source_path_rename(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    _mk(a, "A")
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    original_rename = Path.rename

    def fail_source_rename(self, target):
        if self == a:
            raise OSError("source Path.rename must not be used for cross-volume files")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_source_rename)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(a, tmp_path / "arch" / "a.txt")
    tx.commit()
    assert (tmp_path / "arch" / "a.txt").read_text(encoding="utf-8") == "A"
    ledger.ArchiveTransaction.restore(tx.entries)
    assert a.read_text(encoding="utf-8") == "A"


def test_cross_volume_partial_copy_is_cleaned_before_rollback(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    _mk(a, "A")
    _mk(b, "B")
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    original_copy = ledger.shutil.copy2

    def flaky_copy(src, dst):
        if Path(src) == b:
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(b"partial")
            raise OSError("simulated copy failure")
        return original_copy(src, dst)

    monkeypatch.setattr(ledger.shutil, "copy2", flaky_copy)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(a, tmp_path / "arch" / "a.txt")
    tx.stage(b, tmp_path / "arch" / "b.txt")
    with pytest.raises(ledger.ArchiveError, match="已回滚"):
        tx.commit()
    assert a.read_text(encoding="utf-8") == "A"
    assert b.read_text(encoding="utf-8") == "B"
    assert not (tmp_path / "arch" / "a.txt").exists()
    assert not (tmp_path / "arch" / "b.txt").exists()
    assert tx.verify_restored() is True


def test_cross_volume_rollback_failure_is_reported(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    _mk(a, "A")
    _mk(b, "B")
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    original_copy = ledger.shutil.copy2

    def flaky_copy(src, dst):
        src_path, dst_path = Path(src), Path(dst)
        if src_path == b:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.write_bytes(b"partial")
            raise OSError("simulated copy failure")
        if src_path == tmp_path / "arch" / "a.txt":
            raise OSError("simulated rollback failure")
        return original_copy(src, dst)

    monkeypatch.setattr(ledger.shutil, "copy2", flaky_copy)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(a, tmp_path / "arch" / "a.txt")
    tx.stage(b, tmp_path / "arch" / "b.txt")
    with pytest.raises(ledger.ArchiveError, match="回滚异常"):
        tx.commit()
    assert not (tmp_path / "arch" / "b.txt").exists(), "半拷贝目标必须清理"


def test_cross_volume_external_target_is_not_deleted(tmp_path, monkeypatch):
    src = tmp_path / "a.txt"
    dst = tmp_path / "arch" / "a.txt"
    _mk(src, "source")
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    original_rename = Path.rename

    def race_rename(self, target):
        if target == dst and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text("external", encoding="utf-8")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", race_rename)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(src, dst)
    with pytest.raises(ledger.ArchiveError):
        tx.commit()
    assert src.read_text(encoding="utf-8") == "source"
    assert dst.read_text(encoding="utf-8") == "external"
    assert not list(dst.parent.glob(".a.txt.ppn-tmp-*"))


def test_cross_volume_source_cleanup_failure_keeps_complete_destination(tmp_path, monkeypatch):
    src = tmp_path / "proj"
    dst = tmp_path / "arch" / "proj"
    _mk(src / "data.txt", "complete")
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    original_rmtree = ledger.shutil.rmtree

    def fail_source_cleanup(path, *args, **kwargs):
        if Path(path) == src:
            raise OSError("simulated source cleanup failure")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(ledger.shutil, "rmtree", fail_source_cleanup)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(src, dst)
    with pytest.raises(ledger.ArchiveError, match="回滚未完成"):
        tx.commit()
    assert (dst / "data.txt").read_text(encoding="utf-8") == "complete"
    assert (src / "data.txt").exists()
    assert not list(dst.parent.glob(".proj.ppn-tmp-*"))


def test_restore_compensates_already_restored_entries(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    _mk(a, "A")
    _mk(b, "B")
    monkeypatch.setattr(ledger, "same_volume", lambda s, d: False)
    tx = ledger.ArchiveTransaction(allow_cross_volume=True)
    tx.stage(a, tmp_path / "arch" / "a.txt")
    tx.stage(b, tmp_path / "arch" / "b.txt")
    tx.commit()
    original_move = ledger._move

    def flaky_restore(src, dst):
        if src == tmp_path / "arch" / "a.txt" and dst == a:
            raise OSError("simulated restore failure")
        return original_move(src, dst)

    monkeypatch.setattr(ledger, "_move", flaky_restore)
    with pytest.raises(ledger.ArchiveError, match="已补偿"):
        ledger.ArchiveTransaction.restore(tx.entries)
    assert (tmp_path / "arch" / "a.txt").exists()
    assert (tmp_path / "arch" / "b.txt").exists()
    assert not a.exists() and not b.exists()
    assert all(e.status == "moved" for e in tx.entries)


def test_restore_missing_source_is_reported(tmp_path):
    src = tmp_path / "a.txt"
    _mk(src, "A")
    tx = ledger.ArchiveTransaction()
    tx.stage(src, tmp_path / "arch" / "a.txt")
    tx.commit()
    (tmp_path / "arch" / "a.txt").unlink()
    with pytest.raises(ledger.ArchiveError, match="还原源缺失"):
        ledger.ArchiveTransaction.restore(tx.entries)


def test_restore_compensation_failure_is_reported(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    _mk(a, "A")
    _mk(b, "B")
    tx = ledger.ArchiveTransaction()
    tx.stage(a, tmp_path / "arch" / "a.txt")
    tx.stage(b, tmp_path / "arch" / "b.txt")
    tx.commit()
    original_move = ledger._move

    def fail_restore_and_compensation(src, dst):
        if (src == tmp_path / "arch" / "a.txt" and dst == a) or (src == b and dst == tmp_path / "arch" / "b.txt"):
            raise OSError("simulated restore/compensation failure")
        return original_move(src, dst)

    monkeypatch.setattr(ledger, "_move", fail_restore_and_compensation)
    with pytest.raises(ledger.ArchiveError, match="补偿异常"):
        ledger.ArchiveTransaction.restore(tx.entries)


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
