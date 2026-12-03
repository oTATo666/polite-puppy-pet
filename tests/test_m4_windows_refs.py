"""M4 方向 B · 真实 Windows 引用解析集成测试（真实 .lnk、任务计划、运行中进程）。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.archaeology import policy, references


def _create_real_windows_lnk(lnk_path: Path, target_path: Path) -> None:
    """用 Windows WScript.Shell COM 在临时目录创建真实 .lnk 快捷方式（仅测试脚手架）。"""
    esc_lnk = str(lnk_path).replace("'", "''")
    esc_tgt = str(target_path).replace("'", "''")
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{esc_lnk}'); "
        f"$sc.TargetPath = '{esc_tgt}'; "
        "$sc.Save()"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps_script],
        shell=False,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"创建真实 .lnk 失败：{proc.stderr}"
    assert lnk_path.is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="真实 .lnk 集成测试仅在 Windows 运行")
def test_real_windows_lnk_blocks_archiving_and_reports_lnk_path(tmp_path):
    """在临时目录生成真实 .lnk 指向候选包目录，确认方向 B 命中引用、拦截归档并报出 .lnk 路径。"""
    candidate_dir = tmp_path / "PolitePuppy_v2.8"
    candidate_dir.mkdir()
    exe_in_dir = candidate_dir / "PolitePuppy.exe"
    exe_in_dir.write_bytes(b"MZ-dummy")

    shortcuts_dir = tmp_path / "DesktopMock"
    shortcuts_dir.mkdir()
    real_lnk = shortcuts_dir / "礼貌小狗旧版.lnk"
    _create_real_windows_lnk(real_lnk, exe_in_dir)

    # 1. 纯 Python 解析真实 .lnk 目标
    resolved = references.resolve_lnk_target(real_lnk)
    assert resolved is not None
    assert resolved.name.lower() == "politepuppy.exe"

    # 2. windows_lnk_provider 命中并精准报出 .lnk 路径
    res = references.check(candidate_dir, [references.windows_lnk_provider([shortcuts_dir])])
    assert res.blocked is True
    assert any(h.kind == "lnk" and Path(h.source).resolve() == real_lnk.resolve() for h in res.hits)

    # 3. 与方向 B policy.decide 联动：已被取代且超 30 天的旧版，命中 .lnk 必须拦截（ROLE_BLOCKED）
    c_curr = policy.Candidate.from_name("PolitePuppy_v2.9", is_trusted=True, age_days=1)
    c_prev = policy.Candidate.from_name("PolitePuppy_v2.8", is_trusted=True, age_days=10)
    c_old = policy.Candidate.from_name("PolitePuppy_v2.7", is_trusted=True, age_days=60, referenced=res.blocked)
    decisions = {d.id: d for d in policy.decide([c_curr, c_prev, c_old])}
    assert decisions["PolitePuppy_v2.7"].role == policy.ROLE_BLOCKED


def test_windows_scheduled_task_provider_detects_action_and_workdir(tmp_path):
    target = tmp_path / "old_release_v1"
    target.mkdir()
    fake_csv = (
        '"TaskName","Task To Run","Start In"\n'
        f'"\\PolitePuppyOld","{target}\\run.exe --nightly","{target}"\n'
        '"\\OtherTask","C:\\Windows\\System32\\notepad.exe","C:\\Windows"\n'
    )
    res = references.check(target, [references.windows_scheduled_task_provider(query_fn=lambda: fake_csv)])
    assert res.blocked is True
    assert any(h.kind == "scheduled_task" and "PolitePuppyOld" in h.source for h in res.hits)


def test_windows_process_provider_detects_running_exe_inside_target_dir(tmp_path):
    target = tmp_path / "app_v2"
    target.mkdir()
    running = [target / "bin" / "worker.exe", tmp_path / "other" / "foo.exe"]
    res = references.check(target, [references.windows_process_provider(enum_fn=lambda: running)])
    assert res.blocked is True
    assert len(res.hits) == 1
    assert res.hits[0].kind == "process"
    assert "worker.exe" in res.hits[0].source
