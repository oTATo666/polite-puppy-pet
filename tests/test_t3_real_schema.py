"""T3 真实诺言 v1.5 交付包 schema 回归：嵌套顶层文件夹 + Markdown 验收报告 + dict 门禁 + glob 内层源码包。

全部用临时构造包自动测，纯内存流式，零落盘解压；复刻真实包的结构特征而非依赖 62MB 实物。
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from app.assistant import verifier
from app.core import config

TOP = "Pkg_v1.5_PR-TEST_完整交付与验收包/"
INNER_ROOT = "promise_v1.5_dev_src/"
COMMIT = "e2ad9568934f1b9f81d244d5e4f7818c43792ffd"
INNER_FILES = {
    "packages/core/a.py": b"def a():\n    return 1\n",
    "packages/core/b.py": b"def b():\n    return 2\n",
    "tools/verify/t.py": b"def test_t():\n    assert True\n",
}
GATE_NAMES = ["gate_1_static", "gate_2_ast", "gate_p5_quota"]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _zip_bytes(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def assemble_real(
    path: Path,
    *,
    inner_files=None,
    checked=None,
    overall=True,
    gate_drop=False,
    md_hash_tamper=False,
    with_evidence=True,
    decoy_sums=False,
    inner_zip_name="promise_v1.5_dev_src.zip",
    commit=COMMIT,
    tamper_outer=False,
    extra_md_only=False,
    drop_rel="",
) -> Path:
    inner_files = dict(INNER_FILES if inner_files is None else inner_files)
    if checked is None:
        checked = {rel: _sha(data) for rel, data in inner_files.items()}
    inner_members = {INNER_ROOT + rel: data for rel, data in inner_files.items()}
    inner_bytes = _zip_bytes(inner_members)

    app_exe = b"FAKE-EXE-BYTES\x00\x01"
    ps1 = b"# create shortcut\nWrite-Host hi\n"
    readme = "使用说明\n这是测试交付包。\n".encode("utf-8")
    dev_rel = "02_开发源码包/" + inner_zip_name
    exe_rel = "01_可直接双击运行/App/app.exe"
    ps1_rel = "04_快捷方式与校验/create_shortcut.ps1"
    readme_rel = "使用说明_README.txt"
    sums_rel = "04_快捷方式与校验/SHA256SUMS.txt"
    ev_rel = "05_验收报告与门禁证据/evidence.json"
    md_rel = "05_验收报告与门禁证据/ACCEPTANCE_REPORT_PR-TEST_ZH.md"

    sums_text = "".join(
        f"{_sha(data)}  {rel}\n"
        for rel, data in [(exe_rel, app_exe), (dev_rel, inner_bytes), (ps1_rel, ps1), (readme_rel, readme)]
    )
    sums_bytes = sums_text.encode("utf-8")

    gate_names = GATE_NAMES[:-1] if gate_drop else GATE_NAMES
    evidence = {
        "batch_id": "PR-TEST",
        "checked_files_sha256": checked,
        "gates": {name: {"passed": True, "gate_version": "1.4.0"} for name in gate_names},
        "git": {"commit_hash": commit, "working_tree_clean": True},
        "overall_passed": overall,
        "generated_at_utc": "2026-11-28T15:45:35Z",
        "timestamps": None,
        "inner_source_package": None,
    }
    ev_bytes = json.dumps(evidence, ensure_ascii=False).encode("utf-8")

    deliv = [
        (exe_rel, app_exe), (dev_rel, inner_bytes), (ps1_rel, ps1),
        (sums_rel, sums_bytes), (readme_rel, readme), (ev_rel, ev_bytes),
    ]
    lnk_rel = "04_快捷方式与校验/shortcut.lnk"
    lnk_bytes = b"FAKE-LNK-SHORTCUT\x00"
    if extra_md_only:
        deliv.append((lnk_rel, lnk_bytes))
    deliv_hashes = {rel: _sha(data) for rel, data in deliv}
    if md_hash_tamper:
        deliv_hashes[exe_rel] = "0" * 64

    lines = [
        "# Promise v1.5 · PR-TEST 验收与交付报告",
        "",
        f"- **Git 提交哈希**：`{commit}`（短哈希 `{commit[:8]}`）",
        f"- **自动化门禁总览**：`{len(GATE_NAMES)}/{len(GATE_NAMES)}` 全部通过（`overall_passed = True`）",
        "",
        "## 二、自动化门禁全绿清单",
        "",
        "| 序号 | 门禁名称 | 状态 |",
        "|---|---|---|",
    ]
    lines += [f"| {i} | `{name}` | **PASS** |" for i, name in enumerate(GATE_NAMES, 1)]
    lines += [
        "",
        "## 三、锁定门禁文件校验",
        "",
        "| 锁定文件相对路径 | SHA256 |",
        "|---|---|",
    ]
    lines += [f"| `{rel}` | `{_sha(data)}` |" for rel, data in inner_files.items()]
    lines += [
        "",
        "## 五、本交付包主要产物 SHA256 清单（相对路径）",
        "",
        "| 相对路径 | 大小 (Bytes) | SHA256 |",
        "|---|---|---|",
    ]
    lines += [f"| `{rel}` | `1,024` | `{deliv_hashes[rel]}` |" for rel, _ in deliv]
    md_bytes = "\n".join(lines).encode("utf-8")

    outer = {
        TOP + exe_rel: app_exe + (b"TAMPER" if tamper_outer else b""),
        TOP + dev_rel: inner_bytes,
        TOP + ps1_rel: ps1,
        TOP + readme_rel: readme,
        TOP + sums_rel: sums_bytes,
        TOP + md_rel: md_bytes,
    }
    if extra_md_only:
        outer[TOP + lnk_rel] = lnk_bytes
    if with_evidence:
        outer[TOP + ev_rel] = ev_bytes
    if decoy_sums:
        outer[TOP + "01_可直接双击运行/App/assets/SHA256SUMS.txt"] = (
            f"{_sha(b'gif')}  logo.gif\n".encode("utf-8")
        )
    if drop_rel:
        outer.pop(TOP + drop_rel, None)
    path.write_bytes(_zip_bytes(outer))
    return path


@pytest.fixture()
def cfg():
    return config.default_config()


@pytest.fixture()
def data_dir(tmp_path):
    return tmp_path / "ud"


def test_real_schema_nested_trusted(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "real.zip")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "trusted", res["differences"]
    assert res["summary"]["l1"] == "4/4"
    assert res["summary"]["l2"] == "6/6"
    assert res["summary"]["l3"] == "3/3"
    assert res["summary"]["l4"] == "3/3"
    assert res["summary"]["l5"] == "e2ad9568"
    assert res["level_reached"] == 6
    assert res["differences"] == []


def test_real_schema_dict_gates_count_mismatch(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "gates.zip", gate_drop=True)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert res["summary"]["l3"] == "2/2"
    assert any(d["kind"] == "gate_count_mismatch" for d in res["differences"])


def test_real_schema_overall_false_mismatch(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "overall.zip", overall=False)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["kind"] == "overall_not_passed" for d in res["differences"])


def test_real_schema_md_report_hash_mismatch(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "mdtamper.zip", md_hash_tamper=True)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["level"] == 2 and d["kind"] == "report_hash_mismatch" for d in res["differences"])


def test_real_schema_inner_one_byte_mismatch(cfg, data_dir, tmp_path):
    bad_inner = dict(INNER_FILES)
    bad_inner["packages/core/a.py"] = INNER_FILES["packages/core/a.py"] + b"X"
    old_checked = {rel: _sha(data) for rel, data in INNER_FILES.items()}
    pkg = assemble_real(tmp_path / "inner.zip", inner_files=bad_inner, checked=old_checked)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(
        d["level"] == 4 and d["file"] == "packages/core/a.py" and d["kind"] == "inner_source_hash_mismatch"
        for d in res["differences"]
    )
    assert res["summary"]["l1"] == "4/4"
    assert res["summary"]["l2"] == "6/6"


def test_real_schema_inner_glob_discovery(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "glob.zip", inner_zip_name="promise_v1.5_dev_src.zip")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["summary"]["l4"] == "3/3", "inner_source_package=null 时按 *dev_src*.zip glob 发现内层包"
    assert res["verdict"] == "trusted"


def test_real_schema_multiple_sums_picks_delivery(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "decoy.zip", decoy_sums=True)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["summary"]["l1"] == "4/4", "多个 SHA256SUMS 时取最浅的交付清单，而非资产清单"
    assert res["verdict"] == "trusted"


def test_real_schema_locked_files_excluded_from_l2(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "locked.zip")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["summary"]["l2"] == "6/6", "应用内部锁定文件行不计入交付级 L2（归 L4）"
    assert not any(d["level"] == 2 for d in res["differences"])


def test_real_schema_no_evidence_undetermined(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "noev.zip", with_evidence=False)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "undetermined"
    assert res["verdict"] != "trusted"


def test_real_schema_outer_byte_tamper_mismatch(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "outertamper.zip", tamper_outer=True)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["level"] == 1 and d["kind"] == "hash_mismatch" for d in res["differences"])
    assert any(d["level"] == 2 and d["kind"] == "report_hash_mismatch" for d in res["differences"])


def test_real_schema_md_only_deliverable_present_trusted(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "lnk.zip", extra_md_only=True)
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "trusted", res["differences"]
    assert res["summary"]["l2"] == "7/7"
    assert res["summary"]["l1"] == "4/4"


def test_real_schema_missing_md_only_deliverable_flags_l2(cfg, data_dir, tmp_path):
    # O7：仅出现在 Markdown 报告（不在 SHA256SUMS）的交付产物被删除，L2 必须报缺失而非静默缩小分母
    pkg = assemble_real(
        tmp_path / "droplnk.zip", extra_md_only=True, drop_rel="04_快捷方式与校验/shortcut.lnk"
    )
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert res["summary"]["l1"] == "4/4", "SHA256SUMS 未列该产物，L1 不受影响"
    assert res["summary"]["l2"] == "6/7"
    assert any(
        d["level"] == 2 and d["kind"] == "missing_in_package" and d["file"] == "04_快捷方式与校验/shortcut.lnk"
        for d in res["differences"]
    )


def test_real_schema_missing_sums_deliverable_flags_l1_and_l2(cfg, data_dir, tmp_path):
    pkg = assemble_real(tmp_path / "dropexe.zip", drop_rel="01_可直接双击运行/App/app.exe")
    res = verifier.verify_package(pkg, cfg, data_dir=data_dir)
    assert res["verdict"] == "mismatch"
    assert any(d["level"] == 1 and d["kind"] == "missing_in_package" for d in res["differences"])
    assert any(d["level"] == 2 and d["kind"] == "missing_in_package" for d in res["differences"])