"""AG-1C · v2.9 完整母体托管层、同源 Next HTTP JSON API（iframe 避坑）与无头隔离测试。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from app.pet_shell.bridge import PetBridge
from app.pet_shell.legacy_host import (
    REQUIRED_LEGACY_API_METHODS,
    CombinedWindowApi,
    LegacyV29Host,
)
from app.pet_shell.runtime import UI_DIR, _LocalAssetServer


class _StubLegacyApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    def get_token(self) -> str:
        return "stub-tok"

    def chat(self, payload: dict) -> dict:
        self.calls.append(("chat", (payload,)))
        return {"ok": True, "reply": "汪"}

    def hide_window(self) -> None:
        self.calls.append(("hide_window", ()))

    def toggle_chat(self) -> None:
        self.calls.append(("toggle_chat", ()))

    def resize_chat(self, w: int, h: int) -> dict:
        self.calls.append(("resize_chat", (w, h)))
        return {"ok": True, "w": w, "h": h}

    def get_chat_size(self) -> dict:
        return {"ok": True, "w": 960, "h": 700}

    def pet_say(self, text: str = "") -> None:
        self.calls.append(("pet_say", (text,)))

    def pet_state(self, state: str = "") -> None:
        self.calls.append(("pet_state", (state,)))

    def voice_start(self, lang: str = "zh-CN") -> dict:
        return {"ok": True, "lang": lang}

    def voice_poll(self) -> dict:
        return {"ok": True, "text": ""}

    def voice_stop(self) -> dict:
        return {"ok": True}

    def stop_speak(self) -> dict:
        return {"ok": True}


# ---------------- 1. CombinedWindowApi 10 方法完备与双窗事件转发 ----------------

def test_combined_window_api_exposes_all_10_legacy_methods_and_forwards_pet_events():
    stub = _StubLegacyApi()
    events_seen: list[tuple] = []
    api = CombinedWindowApi(
        stub,
        on_hide_window=lambda: events_seen.append(("hide",)),
        on_resize_window=lambda w, h: (events_seen.append(("resize", w, h)) or {"ok": True, "w": w, "h": h}),
        on_pet_say=lambda t: events_seen.append(("pet_say", t)),
        on_pet_state=lambda s: events_seen.append(("pet_state", s)),
    )
    for name in REQUIRED_LEGACY_API_METHODS:
        assert callable(getattr(api, name, None)), f"缺少旧版 index.html 必需方法：{name}"

    assert api.get_token() == "stub-tok"
    assert api.chat({"msg": "hi"})["ok"] is True
    api.pet_say("测试气泡")
    api.pet_state("thinking")
    api.hide_window()
    assert api.resize_window(1000, 720)["w"] == 1000

    assert ("pet_say", "测试气泡") in events_seen
    assert ("pet_state", "thinking") in events_seen
    assert ("hide",) in events_seen
    assert ("resize", 1000, 720) in events_seen


# ---------------- 2. 同源 Next HTTP JSON API（彻底规避 iframe 无法读 pywebview.api） ----------------

def test_next_asset_server_http_json_api_works_without_pywebview_api(tmp_path):
    data_dir = tmp_path / "中文数据"
    bridge = PetBridge(data_dir)
    srv = _LocalAssetServer(UI_DIR, data_dir / "skins", bridge_provider=lambda: bridge)
    base_url = srv.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        def post_api(method: str, args: list | None = None, *, url_base: str = base_url):
            req = urllib.request.Request(
                f"{url_base}/api/{method}",
                data=json.dumps(args or []).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        # 抽屉内 5 大核心接口通过同源 HTTP POST 真实生效
        st, body = post_api("get_state")
        assert st == 200 and body["result"]["pet_size_px"] == 220

        st, body = post_api("set_pet_size", ["small"])
        assert st == 200 and body["result"]["ok"] is True and body["result"]["size_px"] == 180

        st, body = post_api("get_latest_report", [True])
        assert st == 200 and "health" in body["result"]

        st, body = post_api("list_verifications", [10])
        assert st == 200 and isinstance(body["result"], list)

        st, body = post_api("list_archaeology", [10])
        assert st == 200 and "batches" in body["result"]

        st, body = post_api("list_commitments", [10])
        assert st == 200 and "open" in body["result"]

        # 非白名单方法被 404 拒绝
        try:
            post_api("__init__")
            assert False, "非白名单方法不应放行"
        except urllib.error.HTTPError as exc:
            assert exc.code == 404

        # 错误 token 被 403 拒绝
        bad_base = base_url.rsplit("/", 1)[0] + "/wrong-token"
        try:
            post_api("get_state", url_base=bad_base)
            assert False, "错误 token 不应放行"
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
    finally:
        srv.stop()


# ---------------- 3. LegacyV29Host 真实拉起 LocalServer 承载 index.html 并优雅关闭 ----------------

def test_legacy_v29_host_starts_serves_index_html_and_stops_cleanly(tmp_path):
    host = LegacyV29Host(tmp_path / "ud")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        base_url = host.start()
        assert base_url.startswith("http://127.0.0.1:")
        with opener.open(f"{base_url}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8", errors="replace")
            assert "v2ShowStage" in html and "pywebview.api" in html

        api = host.create_window_api()
        for name in REQUIRED_LEGACY_API_METHODS:
            assert callable(getattr(api, name, None))
        assert len(api.get_token()) > 0
    finally:
        host.stop()


# ---------------- 4. 零侵入抽屉脚本与 panel.html iframe 兼容核验 ----------------

def test_next_drawer_js_and_panel_html_iframe_contract():
    drawer_js = (UI_DIR / "next_drawer.js").read_text(encoding="utf-8")
    assert "v2ShowStage" in drawer_js
    assert "__ppnOpenDrawer" in drawer_js
    assert "ppn-next-drawer" in drawer_js

    panel_html = (UI_DIR / "panel.html").read_text(encoding="utf-8")
    assert "../api/" in panel_html
    assert 'mode' in panel_html and "ppn:switchTab" in panel_html


# ---------------- 5. 无头 CLI 零 legacy_v29 / GUI 导入 + safety.py 冻结哈希 ----------------

def test_headless_cli_never_imports_legacy_v29_or_gui():
    repo = Path(__file__).resolve().parents[1]
    code = (
        "import sys; from app import main; "
        "assert main.main(['--version']) == 0; "
        "assert '_ppn_legacy_v29_main' not in sys.modules; "
        "assert 'webview' not in sys.modules and 'pystray' not in sys.modules"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(repo), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_safety_py_frozen_and_no_wav_in_repo_after_legacy_migration():
    repo = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256((repo / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"
    wavs = [p for p in repo.rglob("*.wav") if ".venv" not in p.parts]
    assert wavs == [], f"repo 内禁止存在 .wav 语音文件：{wavs}"
