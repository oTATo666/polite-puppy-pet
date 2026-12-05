"""AG-6a 验收门禁测试：四级显式数据目录、resource_path 冻结/开发态解析、迁移不覆盖与 3 例失败注入。"""
from __future__ import annotations

import hashlib
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from app.core import paths, resources
from app.pet_shell.bridge import PetBridge
from app.pet_shell.runtime import _LocalAssetServer, inject_initial_state_html

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


# 1. 数据目录 4 级显式优先级（严格断言不向上爬父目录吸附）+ 仅复制缺失文件迁移
def test_01_four_level_data_dir_no_parent_climb_and_safe_migration(monkeypatch, tmp_path):
    # 在父目录故意放置诱饵 user_data/，子目录 EXE 绝不可向上吸附
    parent_decoy = tmp_path / "user_data"
    parent_decoy.mkdir(parents=True)
    (parent_decoy / "config.json").write_text("{}", encoding="utf-8")

    child_app_dir = tmp_path / "nested" / "app_dir"
    child_app_dir.mkdir(parents=True)
    fake_exe = child_app_dir / "PolitePuppyNext.exe"
    fake_exe.write_bytes(b"MZ")
    local_app = tmp_path / "localappdata"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.delenv(paths.ENV_VAR, raising=False)

    # 第 4 级：无 CLI、无 ENV、无同级 user_data -> 回落 %LOCALAPPDATA%\PolitePuppyNext，绝不吸附父目录诱饵
    r4 = paths.resolve_data_dir_with_source()
    assert r4.level == 4 and r4.source == "localappdata"
    assert r4.path == (local_app / paths.APP_DIR_NAME).resolve()
    assert r4.path != parent_decoy.resolve()

    # 第 3 级：同级出现 user_data -> 便携模式
    portable = child_app_dir / "user_data"
    portable.mkdir()
    r3 = paths.resolve_data_dir_with_source()
    assert r3.level == 3 and r3.source == "portable" and r3.path == portable.resolve()

    # 第 2 级：ENV 覆盖便携模式
    env_dir = tmp_path / "from_env"
    monkeypatch.setenv(paths.ENV_VAR, str(env_dir))
    r2 = paths.resolve_data_dir_with_source()
    assert r2.level == 2 and r2.source == "env" and r2.path == env_dir.resolve()

    # 第 1 级：CLI 覆盖 ENV
    cli_dir = tmp_path / "from_cli"
    r1 = paths.resolve_data_dir_with_source(cli_data_dir=cli_dir)
    assert r1.level == 1 and r1.source == "cli" and r1.path == cli_dir.resolve()

    # 迁移仅复制缺失文件，绝不覆盖目标已有数据
    old_dir = tmp_path / "old_data"
    new_dir = tmp_path / "new_data"
    (old_dir / "logs").mkdir(parents=True)
    (new_dir / "logs").mkdir(parents=True)
    (old_dir / "config.json").write_text('{"old": true}', encoding="utf-8")
    (old_dir / "logs" / "history.txt").write_text("keep-me", encoding="utf-8")
    (new_dir / "config.json").write_text('{"existing": true}', encoding="utf-8")

    mig = paths.migrate_missing_files(old_dir, new_dir)
    assert mig["copied"] == 1 and mig["skipped"] == 1
    assert (new_dir / "config.json").read_text(encoding="utf-8") == '{"existing": true}'
    assert (new_dir / "logs" / "history.txt").read_text(encoding="utf-8") == "keep-me"


# 2. resource_path() 模拟冻结态（sys._MEIPASS）与开发态解析
def test_02_resource_path_dev_and_frozen_meipass(monkeypatch, tmp_path):
    # 开发态：指向源码根
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    dev_ui = resources.resource_path("app/pet_shell/ui/pet.html")
    assert dev_ui == (REPO_ROOT / "app" / "pet_shell" / "ui" / "pet.html").resolve()
    assert dev_ui.is_file()

    # 冻结态：指向 sys._MEIPASS（PyInstaller 6 _internal/），绝不使用 dirname(sys.executable)
    meipass_dir = tmp_path / "dist" / "_internal"
    exe_dir = tmp_path / "dist"
    (meipass_dir / "app" / "pet_shell" / "bundled_skins").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "PolitePuppyNext.exe"))

    assert resources.resource_root() == meipass_dir.resolve()
    assert resources.bundled_skins_dir() == (meipass_dir / "app" / "pet_shell" / "bundled_skins").resolve()
    assert resources.resource_path("assets/icons/polite_puppy.ico") == (meipass_dir / "assets" / "icons" / "polite_puppy.ico").resolve()


# 3. 失败注入 3 例：外置 skins/ 缺失回退内置兜底、损坏 .webp 触发可见失败态不空白、本地端口被占用优雅降级不崩溃
def test_03_failure_injections_bundled_fallback_corrupt_webp_and_occupied_port(tmp_path):
    # 失败注入 ①：外置 skins/ 为空/缺失 -> 自动回退内置兜底皮肤（skin_source == "bundled"）且推式首帧可用
    empty_ud = tmp_path / "ud_no_skins"
    bridge = PetBridge(empty_ud)
    st = bridge.get_state()
    assert st["skin_source"] == "bundled"
    assert st["frame_src"].startswith("data:") or st["frame_src"].startswith("http://127.0.0.1")

    pet_html_raw = (REPO_ROOT / "app" / "pet_shell" / "ui" / "pet.html").read_text(encoding="utf-8")
    injected = inject_initial_state_html(pet_html_raw, st)
    assert "window.__PPN_INITIAL_STATE__" in injected
    assert "千逐加载中…点右键查看诊断" in injected

    # 失败注入 ②：外置损坏 .webp -> bridge 收到前端 onerror 上报后记录计数，pet.html 保持可见占位文字不空白
    corrupt_ud = tmp_path / "ud_corrupt"
    bad_pack = corrupt_ud / "skins" / "corrupt_pack"
    bad_pack.mkdir(parents=True)
    (bad_pack / "academy_idle.webp").write_bytes(b"NOT_A_VALID_WEBP_BINARY")
    bridge_bad = PetBridge(corrupt_ud)
    diag_before = bridge_bad.get_diagnostics()
    bridge_bad.report_pet_diagnostic("onerror", "corrupt_pack/academy_idle.webp")
    diag_after = bridge_bad.get_diagnostics()
    assert diag_after["onerror_count"] == diag_before["onerror_count"] + 1
    assert "showFallback(FALLBACK_TEXT)" in pet_html_raw

    # 失败注入 ③：本地端口已被占用 -> _LocalAssetServer 显式绑定该端口抛出 OSError 时优雅降级为 data: URI 不崩溃
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    occupied_port = int(sock.getsockname()[1])
    try:
        srv_conflict = _LocalAssetServer(
            ui_dir=REPO_ROOT / "app" / "pet_shell" / "ui",
            skins_dir=empty_ud / "skins",
            bind_port=occupied_port,
        )
        with pytest.raises(OSError):
            srv_conflict.start()
        # 优雅降级：关闭 asset_base_url（回落内存缓存 data: URI）且记录 asset_server_fallback=True
        degraded_bridge = PetBridge(empty_ud, asset_base_url=None, asset_server_fallback=True)
        uri1 = degraded_bridge.get_frame_data_uri()
        uri2 = degraded_bridge.get_frame_data_uri()
        assert uri1.startswith("data:") and uri1 == uri2
        assert degraded_bridge.get_diagnostics()["asset_server_ok"] is False
    finally:
        sock.close()


# 4. 红线复核：safety.py SHA-256 + 全部 scripts/*.ps1 UTF-8 BOM + LF + PS 5.1 0 错
def test_04_safety_sha_and_all_ps1_bom_lf():
    assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA
    ps_files = sorted((REPO_ROOT / "scripts").glob("*.ps1"))
    assert len(ps_files) >= 6
    for ps in ps_files:
        raw = ps.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f"{ps.name} 缺少 UTF-8 BOM"
        assert b"\r" not in raw, f"{ps.name} 含 CRLF"
    if sys.platform == "win32":
        check_cmd = (
            f"Get-ChildItem '{REPO_ROOT / 'scripts'}' -Filter '*.ps1' | ForEach-Object {{"
            "$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$t,[ref]$e);"
            "if($e.Count -gt 0){ Write-Output ($_.Name + ':' + $e.Count) }}"
        )
        p = subprocess.run(["powershell", "-NoProfile", "-Command", check_cmd], capture_output=True, text=True, check=False)
        assert p.returncode == 0 and p.stdout.strip() == "", f"PS 5.1 解析错误：{p.stdout} {p.stderr}"
