"""M7 发布自验脚本测试：禁运内容、校验清单、损坏包。"""
from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

from scripts import verify_release as vr


def _make_zip(path: Path, members: dict[str, bytes], *, sums: bool = True) -> Path:
    entries = dict(members)
    if sums:
        lines = [f"{hashlib.sha256(v).hexdigest()}  {k}" for k, v in members.items()]
        entries["SHA256SUMS.txt"] = ("\n".join(lines) + "\n").encode()
    with zipfile.ZipFile(path, "w") as z:
        for k, v in entries.items():
            z.writestr(k, v)
    return path


def test_clean_release_passes(tmp_path):
    p = _make_zip(tmp_path / "ok.zip", {"app/main.py": b"print(1)", "docs/a.md": b"x"})
    assert vr.check(p) == []


def test_library_files_rejected(tmp_path):
    p = _make_zip(tmp_path / "lib.zip", {"app/main.py": b"1", "user_data/songs/a.mp3": b"2"})
    problems = vr.check(p)
    assert any("曲库" in x or "禁运" in x for x in problems)


def test_model_weight_rejected(tmp_path):
    p = _make_zip(tmp_path / "w.zip", {"model/isnet.onnx": b"0"})
    assert any("禁运" in x for x in vr.check(p))


def test_venv_rejected(tmp_path):
    p = _make_zip(tmp_path / "v.zip", {".venv/Scripts/python.exe": b"MZ"})
    assert any("禁运" in x for x in vr.check(p))


def test_hash_mismatch_detected(tmp_path):
    p = tmp_path / "bad.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("a.py", b"real")
        z.writestr("SHA256SUMS.txt", f"{'0'*64}  a.py\n")
    assert any("清单复核失败" in x for x in vr.check(p))


def test_missing_sums_rejected_by_default(tmp_path):
    p = _make_zip(tmp_path / "nosums.zip", {"a.py": b"1"}, sums=False)
    assert any("SHA256SUMS" in x for x in vr.check(p))
    assert vr.check(p, expect_sums=False) == []


def test_corrupt_zip_reported(tmp_path):
    p = tmp_path / "broken.zip"
    p.write_bytes(b"not a zip at all")
    assert any("不是合法 zip" in x for x in vr.check(p))


def test_missing_file_reported(tmp_path):
    assert any("文件不存在" in x for x in vr.check(tmp_path / "nope.zip"))
