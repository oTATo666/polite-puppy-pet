"""T3 交付包验收员测试：8 坏样本门禁 + 部分可信/去重/日报联动/CLI/L6 弱提示。

全部用临时构造包自动测，纯内存流式，零落盘解压。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from app.assistant import nightly, report, verifier
from app.core import config, db

REPO_ROOT = Path(__file__).resolve().parents[1]
INNER_FILES = {"src/a.py": b"print('a')\n", "src/b.py": b"print('b')\n", "src/c.py": b"x = 1\n"}
PAYLOAD = {"README.md": b"# demo\n", "app/main.py": b"def main():\n    pass\n"}
COMMIT = "e2ad9568abcdef1234567890abcdef1234567890ab"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _inner_zip(inner_files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in inner_files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def assemble(
    path: Path,
    *,
    inner_files=None,
    payload=None,
    checked=None,
    sums=None,
    report_hashes=None,
    overall=True,
    gate_n=3,
    gate_count=3,
    fail_gate=False,
    commit=COMMIT,
    report_commit=COMMIT,
    clean=True,
    with_evidence=True,
    inner_name="dev_src.zip",
    extra_members=None,
    slip=False,
    stamps=None,
) -> Path:
    inner_files = dict(INNER_FILES if inner_files is None else inner_files)
    payload = dict(PAYLOAD if payload is None else payload)
    inner_bytes = _inner_zip(inner_files)
    outer = dict(payload)
    outer["dev_src.zip"] = inner_bytes

    if checked is None:
        checked = {name: _sha(data) for name, data in inner_files.items()}
    if sums is None:
        sums = {name: _sha(data) for name, data in outer.items()}
    if report_hashes is None:
        report_hashes = dict(sums)
    if stamps is None:
        stamps = {"built_at": "2026-11-01T10:00:00", "evidence_at": "2026-11-01T11:00:00"}

    gates = [{"id": f"g{i}", "passed": (False if fail_gate and i == 0 else True)} for i in range(gate_n)]
    evidence = {
        "overall_passed": overall,
        "gates": gates,
        "checked_files_sha256": checked,
        "inner_source_package": inner_name,
        "git": {"commit_hash": commit, "working_tree_clean": clean},
        "timestamps": stamps,
    }
    acceptance = {"files_sha256": report_hashes, "git_commit_hash": report_commit, "gate_count": gate_count}

    files = dict(outer)
    if with_evidence:
        files["evidence.json"] = json.dumps(evidence).encode("utf-8")
    files["acceptance_report.json"] = json.dumps(acceptance).encode("utf-8")
    files["SHA256SUMS.txt"] = "".join(f"{h}  {n}\n" for n, h in sums.items()).encode("utf-8")
    if extra_members:
        files.update(extra_members)
    if slip:
        files["../evil.txt"] = b"evil"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


@pytest.fixture()
def cfg():
    return config.default_config()


@pytest.fixture()
def data_dir(tmp_path):
    return tmp_path / "ud"


# ---------------- 坏样本 ① 正常 L1–L5 包判 trusted ----------------

def test_trusted_full_package(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "good.zip")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "trusted"
    assert res["differences"] == []
    assert res["summary"]["l1"] == "3/3"
    assert res["summary"]["l2"] == "3/3"
    assert res["summary"]["l3"] == "3/3"
    assert res["summary"]["l4"] == "3/3"
    assert res["summary"]["l5"] == "e2ad9568"
    assert res["level_reached"] == 6
    assert res["disclaimer"] == verifier.DISCLAIMER
    assert Path(res["ledger_path"]).exists()
    conn = db.connect(data_dir / "puppy.db")
    try:
        row = conn.execute("SELECT verdict, level_reached FROM package_verifications").fetchone()
        assert row["verdict"] == "trusted"
    finally:
        conn.close()


# ---------------- 清单路径归一化：反斜杠 / ./ 前缀不误报 ----------------

def test_manifest_path_normalization(cfg, data_dir, tmp_path):
    bs = chr(92)
    outer = {**PAYLOAD, "dev_src.zip": _inner_zip(INNER_FILES)}
    sums = {n.replace("/", bs): _sha(b) for n, b in outer.items()}
    checked = {
        "./src" + bs + "a.py": _sha(INNER_FILES["src/a.py"]),
        "src/b.py": _sha(INNER_FILES["src/b.py"]),
        "src/c.py": _sha(INNER_FILES["src/c.py"]),
    }
    pkg = assemble(tmp_path / "bs.zip", sums=sums, report_hashes=sums, checked=checked)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "trusted", res["differences"]
    assert res["summary"]["l1"] == "3/3"
    assert res["summary"]["l4"] == "3/3"


# ---------------- 坏样本 ② 改包内 1 字节判 mismatch ----------------

def test_one_byte_change_mismatch(cfg, data_dir, tmp_path):
    bad_payload = dict(PAYLOAD)
    bad_payload["app/main.py"] = PAYLOAD["app/main.py"] + b"X"
    orig_outer = dict(PAYLOAD)
    orig_outer["dev_src.zip"] = _inner_zip(INNER_FILES)
    sums = {n: _sha(b) for n, b in orig_outer.items()}
    pkg = assemble(tmp_path / "byte.zip", payload=bad_payload, sums=sums, report_hashes=sums)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["file"] == "app/main.py" and d["kind"] == "hash_mismatch" for d in res["differences"])


# ---------------- 坏样本 ③ 删 1 条门禁 / overall_passed=false 判 mismatch ----------------

def test_gate_count_mismatch(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "gates.zip", gate_n=2, gate_count=3)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["kind"] == "gate_count_mismatch" for d in res["differences"])


def test_overall_false_mismatch(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "overall.zip", overall=False)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["kind"] == "overall_not_passed" for d in res["differences"])


# ---------------- 坏样本 ④ 改报告中 1 个哈希判 mismatch ----------------

def test_report_hash_mismatch(cfg, data_dir, tmp_path):
    # 报告里 app/main.py 哈希篡改，其余实际文件哈希正确
    sums = {n: _sha(b) for n, b in {**PAYLOAD, "dev_src.zip": _inner_zip(INNER_FILES)}.items()}
    bad_report = dict(sums)
    bad_report["app/main.py"] = "0" * 64
    pkg = assemble(tmp_path / "report2.zip", report_hashes=bad_report)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["kind"] == "report_hash_mismatch" and d["file"] == "app/main.py" for d in res["differences"])


# ---------------- 坏样本 ⑤ L4 内层源码改 1 字节必报 mismatch 并指出文件名 ----------------

def test_l4_inner_source_one_byte_mismatch(cfg, data_dir, tmp_path):
    bad_inner = dict(INNER_FILES)
    bad_inner["src/a.py"] = INNER_FILES["src/a.py"] + b"X"
    old_checked = {n: _sha(b) for n, b in INNER_FILES.items()}
    pkg = assemble(tmp_path / "inner.zip", inner_files=bad_inner, checked=old_checked)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    l4 = [d for d in res["differences"] if d["level"] == 4]
    assert any(d["file"] == "src/a.py" and d["kind"] == "inner_source_hash_mismatch" for d in l4)
    # L1/L2 仍吻合（外层 dev_src.zip 哈希已重算），差异精确锁定在内层源码
    assert res["summary"]["l1"] == "3/3"
    assert res["summary"]["l2"] == "3/3"


# ---------------- 坏样本 ⑥ 无 evidence.json 判 undetermined（绝不 trusted） ----------------

def test_no_evidence_undetermined(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "noev.zip", with_evidence=False)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "undetermined"
    assert res["verdict"] != "trusted"
    assert any("evidence" in r for r in res["downgrade_reasons"])


# ---------------- 坏样本 ⑦ ../evil.txt Zip Slip 被拦截且零落盘 ----------------

def test_zip_slip_blocked_zero_disk(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "slip.zip", slip=True)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "undetermined"
    assert res.get("safety_abort") == "zip_slip"
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path.parent / "evil.txt").exists()
    assert not (tmp_path / "src").exists()
    assert not (data_dir / "evil.txt").exists()


# ---------------- 坏样本 ⑧ 超压缩比 / 超成员数被拒绝 ----------------

def test_over_compression_ratio_rejected(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "bomb.zip", extra_members={"bomb.bin": b"\0" * 200000})
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "undetermined"
    assert res.get("safety_abort") == "ratio"


def test_over_members_rejected(cfg, data_dir, tmp_path):
    cfg["verify"]["max_members"] = 3
    pkg = assemble(tmp_path / "many.zip")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "undetermined"
    assert res.get("safety_abort") == "members"


# ---------------- 部分可信 / L6 弱提示 / 去重 / 日报联动 / CLI ----------------

def test_partial_when_inner_missing(cfg, data_dir, tmp_path):
    pkg = assemble(tmp_path / "partial.zip", inner_name="absent.zip")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "partial"
    assert res["differences"] == []
    assert any("L4" in r for r in res["downgrade_reasons"])


def test_l6_timestamp_weak_hint_no_veto(cfg, data_dir, tmp_path):
    inverted = {"built_at": "2026-11-01T12:00:00", "evidence_at": "2026-11-01T09:00:00"}
    pkg = assemble(tmp_path / "l6.zip", stamps=inverted)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "trusted", "L6 仅提示不否决"
    assert any("L6" in w for w in res["warnings"])


def test_discover_dedup_by_sha(cfg, data_dir, tmp_path):
    watch = tmp_path / "watch"
    watch.mkdir()
    assemble(watch / "p.zip")
    cfg["verify"]["watch_dirs"] = [str(watch)]
    conn = db.init_db(data_dir / "puppy.db")
    try:
        first = verifier.discover_and_verify(cfg, conn, data_dir)
        second = verifier.discover_and_verify(cfg, conn, data_dir)
        assert len(first) == 1
        assert second == [], "已验过的包按整包 SHA 去重，不重复验"
    finally:
        conn.close()


def test_undetermined_package_retryable(cfg, data_dir, tmp_path):
    watch = tmp_path / "watch"
    watch.mkdir()
    pkg = assemble(watch / "p.zip")
    conn = db.init_db(data_dir / "puppy.db")
    try:
        tight = dict(cfg)
        tight["verify"] = dict(cfg["verify"])
        tight["verify"]["max_members"] = 1
        bad = verifier.verify_package(pkg, tight, data_dir=data_dir, conn=conn)
        assert bad["verdict"] == "undetermined"
        assert len(verifier.discover_packages([str(watch)], conn)) == 1, "undetermined 应可重试"
        good = verifier.verify_package(pkg, cfg, data_dir=data_dir, conn=conn)
        assert good["verdict"] == "trusted"
        assert verifier.discover_packages([str(watch)], conn) == [], "确定性结论后才去重"
    finally:
        conn.close()


def test_nightly_dry_run_includes_verify_section(cfg, data_dir, tmp_path):
    watch = tmp_path / "watch"
    watch.mkdir()
    assemble(watch / "delivery.zip")
    cfg["verify"]["watch_dirs"] = [str(watch)]
    result = nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=lambda *a: None)
    md = Path(result["preview_path"]).read_text(encoding="utf-8")
    assert "【验包】" in md
    assert "可信" in md
    assert "新包 1 个已验" in md


def test_dry_run_verify_does_not_persist(cfg, data_dir, tmp_path):
    watch = tmp_path / "watch"
    watch.mkdir()
    assemble(watch / "delivery.zip")
    cfg["verify"]["watch_dirs"] = [str(watch)]
    result = nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=lambda *a: None)
    assert "【验包】" in Path(result["preview_path"]).read_text(encoding="utf-8")
    conn = db.connect(data_dir / "puppy.db")
    try:
        assert conn.execute("SELECT count(*) FROM package_verifications").fetchone()[0] == 0
    finally:
        conn.close()
    assert not list((data_dir / "ledgers").glob("verify_result_*.json")), "干跑不得写验包账本"


def test_dry_run_then_formal_not_polluted(cfg, data_dir, tmp_path):
    watch = tmp_path / "watch"
    watch.mkdir()
    assemble(watch / "delivery.zip")
    cfg["verify"]["watch_dirs"] = [str(watch)]
    nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=lambda *a: None)
    formal = nightly.run_nightly(cfg, data_dir, notify_fn=lambda *a: None)
    md = Path(formal["md_path"]).read_text(encoding="utf-8")
    assert "【验包】" in md, "干跑不得污染去重账本导致正式跑漏验新包"
    assert "可信" in md


def _run_cli(args, data_dir):
    env = dict(os.environ, POLITE_PUPPY_DATA_DIR=str(data_dir))
    return subprocess.run(
        [sys.executable, "-m", "app.main", *args],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
    )


def test_cli_verify_trusted_exit_0(data_dir, tmp_path):
    pkg = assemble(tmp_path / "cli_good.zip")
    proc = _run_cli(["--verify", str(pkg)], data_dir)
    assert proc.returncode == 0
    assert "可信" in proc.stdout
    assert "trusted" in proc.stdout


def test_cli_verify_mismatch_exit_1(data_dir, tmp_path):
    pkg = assemble(tmp_path / "cli_bad.zip", overall=False)
    proc = _run_cli(["--verify", str(pkg)], data_dir)
    assert proc.returncode == 1
    assert "不吻合" in proc.stdout


def test_cli_now_flag_removed(data_dir):
    # T3-F B：--now 曾"承诺立即生日报、实际解析不消费"，已删除；argparse 须拒绝且 help 不再列出
    proc = _run_cli(["--now"], data_dir)
    assert proc.returncode == 2, "--now 死参数已删除，应被 argparse 拒绝"
    assert "--now" not in _run_cli(["--help"], data_dir).stdout


def test_profile_seeded_to_user_data(cfg, data_dir):
    verifier.load_profile("promise_style", data_dir)
    seeded = data_dir / "verify_profiles" / "promise_style.json"
    assert seeded.exists()
    assert json.loads(seeded.read_text(encoding="utf-8"))["profile_id"] == "promise_style"