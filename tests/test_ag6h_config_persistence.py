"""AG-6h 回归测试：彻底修复重启丢失配置（WebView2 持久化 + 外置 settings.json 双向同步 + 壳子配置落盘 + 日志零明文 Key）。"""
from __future__ import annotations

import http.client
import json
import logging
import sys
import types
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from app.core import config, paths
from app.pet_shell import legacy_host
from app.pet_shell.bridge import PetBridge
from app.pet_shell.runtime import GuiRuntime
from app.pet_shell.shell import GuiProbe

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_json(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        headers: dict[str, str] = {}
        if token is not None:
            headers["X-Puppy-Token"] = token
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = {"raw": text}
        return int(resp.status), data
    finally:
        conn.close()


def test_webview_start_uses_non_private_mode_and_external_storage_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """1) webview.start 调用参数必须显式包含 private_mode=False 与外置 user_data/webview2。"""
    ext_data = tmp_path / "ext_user_data"
    captured: dict[str, Any] = {}

    class _FakeEvents:
        def __init__(self) -> None:
            self.closing = _Evt()
            self.moved = _Evt()
            self.resized = _Evt()
            self.loaded = _Evt()
            self.closed = _Evt()

    class _Evt:
        def __iadd__(self, _fn: Any) -> "_Evt":
            return self

    class _FakeWindow:
        def __init__(self, title: str, **kwargs: Any) -> None:
            self.title = title
            self.kwargs = kwargs
            self.events = _FakeEvents()
            self.x = kwargs.get("x", 0)
            self.y = kwargs.get("y", 0)
            self.width = kwargs.get("width", 220)
            self.height = kwargs.get("height", 220)
            self.on_top = kwargs.get("on_top", True)

        def destroy(self) -> None:
            return None

    fake_webview = types.SimpleNamespace(
        create_window=lambda title, **kw: _FakeWindow(title, **kw),
        start=lambda func=None, **kw: captured.update({"func": func, "kwargs": dict(kw)}),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr("app.pet_shell.runtime.probe_gui", lambda: GuiProbe(webview=True, tray=False))
    monkeypatch.setattr("app.pet_shell.runtime.set_app_user_model_id", lambda *_a, **_k: None)

    # 避免拉起真实 v2.9 服务，专注验证 GuiRuntime.run -> webview.start 传参
    class _StubLegacyHost:
        def __init__(self, _data_dir: Path) -> None:
            self.api_token = "stub-tok"

        def start(self, **_kw: Any) -> str:
            raise RuntimeError("stub skip legacy in webview param test")

    monkeypatch.setattr("app.pet_shell.legacy_host.LegacyV29Host", _StubLegacyHost)

    rt = GuiRuntime(data_dir=ext_data)
    kw_preview = rt.webview_start_kwargs()
    assert kw_preview["private_mode"] is False
    expected_storage = (ext_data / "webview2").resolve()
    assert Path(kw_preview["storage_path"]).resolve() == expected_storage
    assert expected_storage.is_dir()

    rc = rt.run()
    assert rc == 0
    assert "kwargs" in captured
    assert captured["kwargs"].get("private_mode") is False
    actual_storage = Path(str(captured["kwargs"].get("storage_path") or "")).resolve()
    assert actual_storage == expected_storage
    assert actual_storage.is_dir()
    assert REPO_ROOT not in actual_storage.parents
    assert "_internal" not in actual_storage.parts


def test_legacy_settings_persist_across_reload_and_port_change_without_leaking_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """2) 写入模型地址/模型名/模式/API Key/语音开关后，重载模块并换端口仍能完整读回，且日志零明文 Key。"""
    ext_data = tmp_path / "ext_user_data"
    fake_api_key = "sk-ag6h-super-secret-do-not-log-987654321"
    monkeypatch.setenv("PUPPY_DISABLE_AUTO_F5", "1")
    caplog.set_level(logging.DEBUG)

    # 第一次启动：写入配置（验证无 Token 401，带 Token 200）
    host1 = legacy_host.LegacyV29Host(ext_data)
    base1 = host1.start(auto_start_clone=False)
    port1 = urlsplit(base1).port or 0
    try:
        st_unauth, _ = _http_json(port1, "GET", "/api/settings")
        assert st_unauth == 401

        st_init, init_data = _http_json(port1, "GET", "/api/settings", token=host1.api_token)
        assert st_init == 200
        assert init_data["ok"] is True
        assert init_data["initialized"] is False

        payload = {
            "settings": {
                "mode": "cloud",
                "localCfg": {
                    "baseUrl": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5:7b",
                },
                "cloudCfg": {
                    "baseUrl": "https://api.deepseek.com/v1",
                    "model": "deepseek-chat",
                    "apiKey": fake_api_key,
                },
                "baseUrl": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "apiKey": fake_api_key,
                "temperature": 0.65,
                "maxTokens": 512,
                "readMode": "clone",
                "voiceMuted": True,
                "voiceAuto": False,
                "handsFree": False,
                "stageOn": False,
                "cloudNoticeAck": True,
                "cloudNoMem": True,
                "ppTransparentBg": False,
                "ppRunMode": "eco",
                "ppChatSize": {"w": 640, "h": 880},
            }
        }
        st_post, post_data = _http_json(
            port1, "POST", "/api/settings", token=host1.api_token, body=payload
        )
        assert st_post == 200
        assert post_data["ok"] is True
        assert post_data["initialized"] is True
        assert post_data["hasApiKey"] is True

        # 确认落盘目标严格位于外置 user_data/v29_data/settings.json，而非 repo/
        settings_file = ext_data / "v29_data" / "settings.json"
        assert settings_file.is_file()
        assert REPO_ROOT not in settings_file.resolve().parents
        disk_obj = json.loads(settings_file.read_text(encoding="utf-8"))
        assert disk_obj["clientSettings"]["mode"] == "cloud"
        assert disk_obj["clientSettings"]["cloudCfg"]["model"] == "deepseek-chat"

        # 模拟 PetApp 旧内存 dict 调用 save_config，确认不会冲掉刚写入的 clientSettings
        stale_cfg = {"pet_scale": 1.1}
        host1._mod.save_config(stale_cfg)
        disk_after = json.loads(settings_file.read_text(encoding="utf-8"))
        assert disk_after["clientSettings"]["cloudCfg"]["baseUrl"] == "https://api.deepseek.com/v1"
    finally:
        host1.stop()

    # 第二次启动：彻底强制重载模块 + 占用 port1 强迫换端口，模拟重启 + localStorage 为空
    sys.modules.pop("_ppn_legacy_v29_main", None)
    import socket

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", port1))
    blocker.listen(1)
    host2 = legacy_host.LegacyV29Host(ext_data)
    try:
        base2 = host2.start(auto_start_clone=False)
        port2 = urlsplit(base2).port or 0
        assert port2 != port1

        st_get, got = _http_json(port2, "GET", "/api/settings", token=host2.api_token)
        assert st_get == 200
        assert got["ok"] is True
        assert got["initialized"] is True
        s = got["settings"]
        assert s["mode"] == "cloud"
        assert s["localCfg"] == {"baseUrl": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"}
        assert s["cloudCfg"]["baseUrl"] == "https://api.deepseek.com/v1"
        assert s["cloudCfg"]["model"] == "deepseek-chat"
        assert s["cloudCfg"]["apiKey"] == fake_api_key
        assert s["readMode"] == "clone"
        assert s["voiceMuted"] is True
        assert s["voiceAuto"] is False
        assert s["handsFree"] is False
        assert s["stageOn"] is False
        assert s["cloudNoticeAck"] is True
        assert s["ppTransparentBg"] is False
        assert s["ppRunMode"] == "eco"
        assert s["ppChatSize"] == {"w": 640, "h": 880}
    finally:
        host2.stop()
        blocker.close()
        sys.modules.pop("_ppn_legacy_v29_main", None)

    # 4) 敏感字段（API Key）绝不能出现在任何日志输出或 pet.log 文件中
    assert fake_api_key not in caplog.text
    pet_log = ext_data / "v29_data" / "pet.log"
    if pet_log.is_file():
        assert fake_api_key not in pet_log.read_text(encoding="utf-8", errors="replace")


def test_external_dotenv_loaded_after_set_external_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 set_external_data_dir() 后会补读外置 user_data/.env 与 user_data/v29_data/.env。"""
    ext_data = tmp_path / "ext_dotenv_ud"
    v29_dir = ext_data / "v29_data"
    v29_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("AG6H_TEST_MODEL_VAR", raising=False)
    monkeypatch.delenv("AG6H_TEST_ROOT_VAR", raising=False)
    (v29_dir / ".env").write_text("AG6H_TEST_MODEL_VAR=qwen2.5-v29\n", encoding="utf-8")
    (ext_data / ".env").write_text(
        "AG6H_TEST_MODEL_VAR=should-not-override-v29\nAG6H_TEST_ROOT_VAR=from-userdata-root\n",
        encoding="utf-8",
    )

    mod = legacy_host.load_legacy_module(ext_data, force_reload=True)
    try:
        assert mod.os.environ.get("AG6H_TEST_MODEL_VAR") == "qwen2.5-v29"
        assert mod.os.environ.get("AG6H_TEST_ROOT_VAR") == "from-userdata-root"
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)


def test_shell_configs_persist_strictly_in_external_user_data(tmp_path: Path) -> None:
    """3) 桌宠壳子坐标、缩放、置顶、静音、形态、Promise 开关全部原子落盘外置 user_data/config.json 并重启原样恢复。"""
    ext_data = tmp_path / "shell_ud"
    b1 = PetBridge(ext_data)
    assert b1.cfg_path.resolve() == (ext_data / "config.json").resolve()
    assert REPO_ROOT not in b1.cfg_path.resolve().parents

    r_rect = b1.save_window_rect("pet", 320, 260, 280, 280, monitor_id="MON1")
    assert r_rect["ok"] is True
    r_size = b1.set_pet_size("large")
    assert r_size["ok"] is True
    r_top = b1.set_pet_on_top(False)
    assert r_top["ok"] is True and r_top["on_top"] is False
    r_mute = b1.set_voice_muted(True)
    assert r_mute["ok"] is True and r_mute["muted"] is True
    r_form = b1.set_form("miko")
    assert r_form["ok"] is True
    r_pw = b1.set_promise_write_enabled(True)
    assert r_pw["ok"] is True

    # 模拟重启：构造全新 PetBridge 与配置加载
    b2 = PetBridge(ext_data)
    st2 = b2.get_state()
    assert st2["pet_size_preset"] == "large"
    assert st2["pet_size_px"] == 280
    assert st2["pet_on_top"] is False
    assert st2["voice"]["muted"] is True
    assert st2["active_form"] == "miko"
    assert b2.get_promise_write_state()["promise_write_enabled"] is True

    raw_cfg = config.load_config(paths.config_path(ext_data))
    assert raw_cfg["window_state"]["pet"]["x"] == 320
    assert raw_cfg["window_state"]["pet"]["y"] == 260
    assert raw_cfg["pet_window"]["on_top"] is False
    assert raw_cfg["voice"]["muted"] is True


def test_legacy_index_html_wires_bidirectional_settings_persistence() -> None:
    """静态守卫：index.html 必须在启动时从 /api/settings 回填，并在保存时同步 POST /api/settings。"""
    src = (REPO_ROOT / "legacy_v29" / "index.html").read_text(encoding="utf-8")
    assert "function hydrateSettingsFromServer()" in src
    assert "function syncSettingsToServer(" in src
    assert 'fetch("/api/settings"' in src
    assert "hydrateSettingsFromServer();" in src
    assert 'setMode(state.mode, { silent: true })' in src
