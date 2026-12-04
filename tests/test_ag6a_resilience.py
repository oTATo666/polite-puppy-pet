"""AG-6a 根治造型不显示：显式 4 级数据目录、冻结态 resource_path、失败注入与推式首帧测试。"""
from __future__ import annotations

import http.client
import json
import re
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core import paths, resources
from app.pet_shell.bridge import PetBridge
from app.pet_shell.runtime import _LocalAssetServer, inject_initial_state_html
from app.pet_shell.shell import GuiProbe, PetShell
from app.pet_shell.state import SkinSession

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------- 1. 4 级显式数据目录优先级 + 严格禁止向上吸附父目录 ----------------

def test_01_four_level_data_dir_priority_and_no_parent_absorption(monkeypatch, tmp_path):
    parent_dir = tmp_path / "workspace"
    # 故意在父级目录放一个 user_data/，验证绝不向上吸附
    parent_user_data = parent_dir / "user_data"
    parent_user_data.mkdir(parents=True)

    prog_dir = parent_dir / "PolitePuppyNext"
    prog_dir.mkdir(parents=True)
    fake_localappdata = tmp_path / "LocalAppData"
    fake_localappdata.mkdir()

    monkeypatch.setattr(paths, "program_root", lambda: prog_dir)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_localappdata))
    monkeypatch.delenv(paths.ENV_VAR, raising=False)

    # 级别 4：无 CLI / 无 env / 无同级便携 user_data -> 必须落到 %LOCALAPPDATA%\PolitePuppyNext，绝不吸附父级 user_data
    r4 = paths.resolve_data_dir_with_source()
    assert r4.level == 4 and r4.source == "localappdata"
    assert r4.path == (fake_localappdata / paths.APP_DIR_NAME).resolve()
    assert r4.path != parent_user_data.resolve()

    # 级别 3：同级存在 user_data/ -> 命中便携模式
    portable = prog_dir / "user_data"
    portable.mkdir()
    r3 = paths.resolve_data_dir_with_source()
    assert r3.level == 3 and r3.source == "portable"
    assert r3.path == portable.resolve()

    # 级别 2：环境变量 POLITE_PUPPY_DATA_DIR 胜过同级便携目录
    env_dir = tmp_path / "env_ud"
    monkeypatch.setenv(paths.ENV_VAR, str(env_dir))
    r2 = paths.resolve_data_dir_with_source()
    assert r2.level == 2 and r2.source == "env"
    assert r2.path == env_dir.resolve()

    # 级别 1：CLI --data-dir 最高优先级，胜过环境变量与便携目录
    cli_dir = tmp_path / "cli_ud"
    r1 = paths.resolve_data_dir_with_source(cli_data_dir=cli_dir)
    assert r1.level == 1 and r1.source == "cli"
    assert r1.path == cli_dir.resolve()

    # 无头 CLI --data-dir <空目录> --check-config 实测验证来源 1 (cli) + bundled 兜底皮肤
    empty_cli = tmp_path / "empty_cli_run"
    proc = subprocess.run(
        [sys.executable, "-m", "app.main", "--data-dir", str(empty_cli), "--check-config"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "source=1 (cli)" in proc.stdout
    assert "skin_source=bundled" in proc.stdout
    assert "frame_ok=True" in proc.stdout


# ---------------- 2. resource_path 冻结态 sys._MEIPASS 定位 + 全库禁 dirname(sys.executable) ----------------

def test_02_resource_path_frozen_meipass_and_zero_exe_dirname_for_resources(monkeypatch, tmp_path):
    fake_meipass = tmp_path / "dist_app" / "_internal"
    bundled_pack = fake_meipass / "app" / "pet_shell" / "bundled_skins" / "chibi_desk_v4"
    bundled_pack.mkdir(parents=True)
    (bundled_pack / "skin.json").write_text("{}", encoding="utf-8")
    (fake_meipass / "legacy_v29").mkdir(parents=True)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)

    assert resources.resource_root() == fake_meipass.resolve()
    assert resources.bundled_skins_dir() == (fake_meipass / "app" / "pet_shell" / "bundled_skins").resolve()
    assert resources.resource_path("legacy_v29") == (fake_meipass / "legacy_v29").resolve()
    assert (resources.bundled_skins_dir() / "chibi_desk_v4" / "skin.json").is_file()

    # 静态守卫：除 paths.py 的 program_root（仅用于便携 user_data 检测）外，全库 app/ 零 sys.executable 引用
    for py_file in sorted((REPO_ROOT / "app").rglob("*.py")):
        if py_file.name == "paths.py" and py_file.parent.name == "core":
            continue
        src = py_file.read_text(encoding="utf-8")
        assert "sys.executable" not in src, f"{py_file} 禁止使用 sys.executable 定位只读资源"


# ---------------- 3. 失败注入 A：删光外置 skins/ -> 自动回落内置兜底皮肤，绝不空白不覆盖外置 ----------------

def test_03_failure_injection_deleted_external_skins_falls_back_to_bundled(tmp_path):
    data_dir = tmp_path / "ud_empty_skins"
    bridge = PetBridge(data_dir)
    # 确认外置 skins/ 确实为空目录（绝不向外置目录写入覆盖）
    assert list((data_dir / "skins").iterdir()) == []

    state = bridge.get_state()
    assert state["active_pack"] == "chibi_desk_v4"
    assert state["skin_source"] == "bundled"
    assert state["frame_src"].startswith("data:image/webp;base64,")
    assert bridge.shell.current_frame() is not None
    assert bridge.shell.current_frame().is_file()

    diag = bridge.get_diagnostics()
    assert diag["skin_source"] == "bundled"
    assert diag["frame_ok"] is True
    assert list((data_dir / "skins").iterdir()) == []


# ---------------- 4. 失败注入 B：外置放入损坏 .webp -> 识别损坏并自动回落内置兜底皮肤 ----------------

def test_04_failure_injection_corrupt_webp_falls_back_to_bundled(tmp_path):
    data_dir = tmp_path / "ud_corrupt_skin"
    ext_pack = data_dir / "skins" / "chibi_desk_v4"
    ext_pack.mkdir(parents=True)
    (ext_pack / "skin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pack_id": "chibi_desk_v4",
                "display_name": "corrupt_ext",
                "forms": {
                    "academy": {"idle": "academy_active.webp", "working": "academy_active.webp"},
                    "miko": {"idle": "miko_reading.webp", "working": "miko_reading.webp"},
                    "slugger": {"idle": "slugger_active.webp", "working": "slugger_active.webp"},
                },
            }
        ),
        encoding="utf-8",
    )
    # 注入损坏的 webp（非法头部 + 0 字节文件）
    (ext_pack / "academy_active.webp").write_bytes(b"NOT_A_VALID_WEBP_CORRUPT_PAYLOAD")
    (ext_pack / "miko_reading.webp").write_bytes(b"")
    (ext_pack / "slugger_active.webp").write_bytes(b"RIFF1234WEBPXXXX")

    shell = PetShell(
        data_dir / "skins",
        gui=GuiProbe(webview=False, tray=False),
        bundled_skins_root=resources.bundled_skins_dir(),
    )
    for form in ("academy", "miko", "slugger"):
        frame = shell.skin.resolve(form, "idle")
        assert frame is not None and frame.is_file()
        assert shell.skin.frame_source(frame) == "bundled"
    assert any("损坏" in w or "回落至内置" in w for w in shell.skin.warnings)
    # 绝不覆盖用户外置损坏文件
    assert (ext_pack / "academy_active.webp").read_bytes() == b"NOT_A_VALID_WEBP_CORRUPT_PAYLOAD"


# ---------------- 5. 失败注入 C：本地端口冲突安全降级 + Host 回环校验 + 方法收口 + no-store ----------------

def test_05_failure_injection_port_conflict_and_asset_server_hardening(tmp_path):
    # 5.1 占用端口引发绑定冲突 -> _LocalAssetServer 抛出 OSError，PetBridge 无本地服务时自动回退 base64 渲染
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    occupied_port = int(blocker.getsockname()[1])
    try:
        ui_dir = resources.resource_path(Path("app") / "pet_shell" / "ui")
        conflict_srv = _LocalAssetServer(
            ui_dir,
            tmp_path / "skins",
            bundled_skins_dir=resources.bundled_skins_dir(),
            bind_port=occupied_port,
        )
        with pytest.raises(OSError):
            conflict_srv.start()

        # 降级构造 PetBridge(asset_base_url=None, asset_server_fallback=True)：仍可产出有效首帧且诊断可观测
        fallback_bridge = PetBridge(tmp_path / "ud_port_fail", asset_base_url=None, asset_server_fallback=True)
        st = fallback_bridge.get_state()
        assert st["frame_src"].startswith("data:image/webp;base64,")
        diag = fallback_bridge.get_diagnostics()
        assert diag["asset_server_ok"] is False and diag["frame_ok"] is True
    finally:
        blocker.close()

    # 5.2 正常 _LocalAssetServer：支持 bundled_skins/、强制 Cache-Control: no-store、Host 校验 403、PUT/DELETE 405
    bridge = PetBridge(tmp_path / "ud_srv")
    ui_dir = resources.resource_path(Path("app") / "pet_shell" / "ui")
    srv = _LocalAssetServer(
        ui_dir,
        bridge.data_dir / "skins",
        bundled_skins_dir=resources.bundled_skins_dir(),
        bridge_provider=lambda: bridge,
    )
    base_url = srv.start()
    bridge.asset_base_url = base_url
    try:
        port = srv._server.server_address[1]
        token = srv.token

        # 请求内置兜底图：200 + Cache-Control: no-store + image/webp
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        try:
            conn.request("GET", f"/{token}/bundled_skins/chibi_desk_v4/academy_static.webp")
            resp = conn.getresponse()
            body = resp.read()
            assert resp.status == 200
            assert resp.getheader("Cache-Control") == "no-store"
            assert resp.getheader("Content-Type") == "image/webp"
            assert body[:4] == b"RIFF" and body[8:12] == b"WEBP"
        finally:
            conn.close()

        # 非回环 Host 头（DNS rebinding）必须返回 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        try:
            conn.request("GET", f"/{token}/ui/pet.html", headers={"Host": "evil.example.com"})
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 403
        finally:
            conn.close()

        # 非 GET/POST 方法必须返回 405
        for method in ("PUT", "DELETE", "PATCH"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
            try:
                conn.request(method, f"/{token}/ui/pet.html")
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 405
            finally:
                conn.close()
    finally:
        srv.stop()


# ---------------- 6. pet.html 推式首帧内联状态 + ≥5s 指数退避 + base64 单次缓存 ----------------

def test_06_pet_html_inline_state_backoff_and_base64_single_read_cache(tmp_path):
    bridge = PetBridge(tmp_path / "ud_inline")
    ui_dir = resources.resource_path(Path("app") / "pet_shell" / "ui")
    srv = _LocalAssetServer(
        ui_dir,
        bridge.data_dir / "skins",
        bundled_skins_dir=resources.bundled_skins_dir(),
        bridge_provider=lambda: bridge,
    )
    base_url = srv.start()
    bridge.asset_base_url = base_url
    try:
        port = srv._server.server_address[1]
        token = srv.token
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        try:
            conn.request("GET", f"/{token}/ui/pet.html")
            resp = conn.getresponse()
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert resp.getheader("Cache-Control") == "no-store"
        finally:
            conn.close()

        # 校验推式首帧内联 JSON 注入有效且字段完整
        m = re.search(r"window\.__PPN_INITIAL_STATE__\s*=\s*(\{.*?\});", html)
        assert m is not None, "pet.html 必须包含 Python 内联注入的 __PPN_INITIAL_STATE__"
        injected = json.loads(m.group(1).replace("<\\/", "</"))
        assert injected["active_pack"] == "chibi_desk_v4"
        assert injected["skin_source"] == "bundled"
        assert "/bundled_skins/chibi_desk_v4/" in injected["frame_src"]

        # 校验指数退避总时长 >= 5000ms、可见占位文案存在且零危险 DOM API
        m_sched = re.search(r"BACKOFF_SCHEDULE_MS\s*=\s*\[([0-9,\s]+)\]", html)
        assert m_sched is not None
        delays = [int(x.strip()) for x in m_sched.group(1).split(",") if x.strip()]
        assert sum(delays) >= 5000
        assert "千逐加载中…点右键查看诊断" in html
        for bad in ("innerHTML", "insertAdjacentHTML", "document.write"):
            assert bad not in html

        # 校验 base64 回退读取一次即缓存（连续 3 次调用仅触发 1 次底层磁盘读取）
        with patch.object(PetBridge, "encode_data_uri", wraps=PetBridge.encode_data_uri) as spy:
            u1 = bridge.get_frame_data_uri()
            u2 = bridge.get_frame_data_uri()
            u3 = bridge.get_frame_data_uri()
            assert u1 == u2 == u3 and u1.startswith("data:image/webp;base64,")
            assert spy.call_count == 1, "base64 回退必须读取一次即缓存"

        # 校验前端诊断上报（onerror 计数 + 初始化耗时）
        d1 = bridge.report_pet_diagnostic("onerror", "mock_err")
        assert d1["onerror_count"] == 1
        d2 = bridge.report_pet_diagnostic("loaded", "bundled", init_ms=42)
        assert d2["init_elapsed_ms"] == 42 and d2["onerror_count"] == 1

        # 校验 </script> 转义防注入
        injected_safe = inject_initial_state_html("<html><head></head></html>", {"active_pack": "</script><img src=x>"})
        assert "</script><img" not in injected_safe
    finally:
        srv.stop()
