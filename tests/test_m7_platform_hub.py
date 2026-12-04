"""AG-5 多平台互联中枢 8 项门禁测试。"""
from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from app.commitments import store as commit_store
from app.commitments.extract import Commitment
from app.core import config, db
from app.pet_shell.bridge import PetBridge
from app.platform_hub.connectors import (
    loopback_get_json,
    probe_all_platforms,
    probe_campus_bridge,
    probe_ollama,
    sanitize_links,
    validate_hub_link,
)
from app.platform_hub.status_server import PuppyStatusServer, sanitize_public_status
from app.promise_bridge.contract import (
    MAX_RESPONSE_BYTES,
    UnsafeExternalUrlError,
    UnsafeHostError,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pick_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MockLoopbackServer:
    def __init__(self, routes: dict[str, tuple[int, Any, dict[str, str]]]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(("GET", self.path))
                status, body, headers = outer.routes.get(
                    self.path, (404, {"error": "not_found"}, {})
                )
                raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _raw_http_request(port: int, method: str, path: str) -> tuple[int, str, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
    try:
        conn.request(method, path, headers={"Connection": "close"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, body, headers
    finally:
        conn.close()


# ---------------- 1. 3 路离线静默降级 ----------------

def test_01_three_way_offline_silent_degrade():
    p_port = _pick_unused_port()
    c_port = _pick_unused_port()
    o_port = _pick_unused_port()

    res = probe_all_platforms(
        promise_url=f"http://127.0.0.1:{p_port}",
        campus_url=f"http://127.0.0.1:{c_port}",
        ollama_url=f"http://127.0.0.1:{o_port}",
        probe_promise_live=True,
        connect_timeout_s=0.4,
        read_timeout_s=0.5,
    )
    assert res["online_count"] == 0
    assert res["total_count"] == 3
    for key in ("promise_core", "campus_bridge", "ollama"):
        assert res[key]["online"] is False
        assert res[key]["status"] == "offline"


# ---------------- 2. HTTP_PROXY 禁代理直连、禁重定向与 ≤256KB 上限 ----------------

def test_02_no_proxy_no_redirects_host_isolation_and_size_cap(monkeypatch):
    for bad in ("http://192.168.1.9:7210", "http://example.com:7210", "https://127.0.0.1:7210"):
        with pytest.raises(UnsafeHostError):
            loopback_get_json(bad, "/healthz")

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    oversize = b'{"blob":"' + (b"X" * (MAX_RESPONSE_BYTES + 128)) + b'"}'

    with _MockLoopbackServer({
        "/healthz": (200, {"ok": True, "pending_audit_count": 2}, {}),
        "/api/audit/pending": (302, {}, {"Location": "http://evil.example.com/steal"}),
        "/api/tags": (200, oversize, {}),
    }) as srv:
        data, err = loopback_get_json(srv.base_url, "/healthz")
        assert err is None and data["ok"] is True

        r_data, r_err = loopback_get_json(srv.base_url, "/api/audit/pending")
        assert r_data is None and r_err == "redirect_blocked:302"

        o_data, o_err = loopback_get_json(srv.base_url, "/api/tags")
        assert o_data is None and o_err is not None and o_err.startswith("response_too_large:")


# ---------------- 3. campus_bridge 待稽核计数解析与 ollama 模型列表解析 ----------------

def test_03_campus_bridge_audit_count_and_ollama_models_parsing():
    # 场景 A：campus_bridge 从 /api/audit/pending 列表解析待稽核计数
    with _MockLoopbackServer({
        "/healthz": (200, {"ok": True, "version": "0.9.1"}, {}),
        "/api/audit/pending": (200, {"items": [{"id": 1}, {"id": 2}, {"id": 3}]}, {}),
    }) as campus_srv:
        campus = probe_campus_bridge(campus_srv.base_url)
        assert campus["online"] is True
        assert campus["status"] == "online"
        assert campus["pending_audit_count"] == 3
        assert campus["version"] == "0.9.1"

    # 场景 B：campus_bridge 直接在 /healthz 暴露计数
    with _MockLoopbackServer({
        "/healthz": (200, {"ok": True, "pending_audit_count": 7}, {}),
    }) as campus_srv2:
        campus2 = probe_campus_bridge(campus_srv2.base_url)
        assert campus2["online"] is True and campus2["pending_audit_count"] == 7

    # Ollama /api/tags 解析在线模型列表
    with _MockLoopbackServer({
        "/api/tags": (
            200,
            {
                "models": [
                    {"name": "qwen2.5:7b", "size": 4500000000},
                    {"name": "llama3.2:3b", "size": 2000000000},
                ]
            },
            {},
        ),
    }) as ollama_srv:
        ol = probe_ollama(ollama_srv.base_url)
        assert ol["online"] is True
        assert ol["status"] == "online"
        assert ol["model_count"] == 2
        assert ol["models"] == ["qwen2.5:7b", "llama3.2:3b"]


# ---------------- 4. 反向状态端点默认关闭（0 监听端口）与无头 CLI 零 GUI 导入 ----------------

def test_04_status_api_disabled_by_default_zero_ports_and_headless_cli(tmp_path):
    cfg = config.default_config()
    assert cfg["platform_hub"]["expose_status_api"] is False
    assert cfg["platform_hub"]["status_api_port"] == 7205

    free_port = _pick_unused_port()
    bridge = PetBridge(tmp_path / "ud")
    bridge.cfg["platform_hub"]["status_api_port"] = free_port
    config.save_config(bridge.cfg_path, bridge.cfg)

    assert bridge.start_status_server() is False
    hub = bridge.hub_status(refresh=False)
    assert hub["status_api"]["enabled"] is False
    assert hub["status_api"]["running"] is False
    assert not any(t.name == "ppn-status-server" for t in threading.enumerate())

    # 端口未被监听
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        assert s.connect_ex(("127.0.0.1", free_port)) != 0

    # 无头 CLI 零 GUI 导入、零 status server 线程
    code = (
        "import sys, threading; from app import main; "
        "assert main.main(['--version']) == 0; "
        "assert 'webview' not in sys.modules and 'pystray' not in sys.modules; "
        "assert not any(t.name == 'ppn-status-server' for t in threading.enumerate())"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


# ---------------- 5. 开启后仅允许 GET /healthz 与 /api/puppy/status 且 0 敏感正文泄露 ----------------

def test_05_status_api_minimal_readonly_endpoints_and_zero_sensitive_leak(tmp_path):
    data_dir = tmp_path / "ud"
    bridge = PetBridge(data_dir)
    port = _pick_unused_port()
    bridge.cfg["platform_hub"]["status_api_port"] = port
    config.save_config(bridge.cfg_path, bridge.cfg)

    # 写入敏感样本：聊天正文、日报正文、承诺邮件正文与绝对路径
    secret_chat = "机密聊天正文_TOP_SECRET_CHAT_9981"
    secret_report = "机密日报正文_TOP_SECRET_REPORT_7742"
    secret_email = "机密邮件正文_TOP_SECRET_EMAIL_5521"
    secret_cred = "sk-live-SUPERSECRETTOKEN12345"

    session = bridge.chat.create_session(title=secret_chat, form="academy")
    bridge.chat._save_turn(
        session["id"],
        "academy",
        f"{secret_chat} {secret_cred}",
        f"回复：{secret_chat}",
        [secret_chat],
        route="local",
        tier="T0",
        model="local",
        fallback=False,
        latency_ms=1,
    )
    reports_dir = data_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-12-03.md").write_text(f"# 日报\n{secret_report}\n{data_dir}\n", encoding="utf-8")

    conn = db.init_db(bridge.db_file)
    try:
        commit_store.upsert(
            conn,
            Commitment(
                summary=secret_email,
                due_at="2026-12-10",
                due_basis="explicit",
                source_date="2026-12-03",
                confidence=0.95,
                message_id=f"msg-secret-1-{data_dir}",
            ),
        )
    finally:
        conn.close()

    try:
        res = bridge.hub_set_status_api_enabled(True)
        assert res["ok"] is True and res["running"] is True

        # 1. GET /healthz -> 200
        code_h, body_h, _ = _raw_http_request(port, "GET", "/healthz")
        assert code_h == 200
        jh = json.loads(body_h)
        assert jh["ok"] is True and jh["service"] == "polite-puppy-next"

        # 2. GET /api/puppy/status -> 200 且仅白名单字段、零敏感泄露
        code_s, body_s, _ = _raw_http_request(port, "GET", "/api/puppy/status")
        assert code_s == 200
        js = json.loads(body_s)
        expected_keys = {
            "service",
            "version",
            "active_form",
            "active_skin",
            "health_ok",
            "health_status",
            "latest_report_date",
            "open_commitments_count",
            "checked_at",
        }
        assert set(js.keys()) == expected_keys
        assert js["latest_report_date"] == "2026-12-03"
        assert js["open_commitments_count"] == 1
        assert js["active_form"] == "academy"

        for forbidden_text in (
            secret_chat,
            secret_report,
            secret_email,
            secret_cred,
            str(data_dir),
            str(data_dir).replace("\\", "/"),
            "C:\\",
            "D:\\",
        ):
            assert forbidden_text not in body_s
            assert forbidden_text not in body_h

        # 3. 非白名单路径返回 404
        for bad_path in ("/api/chat", "/config.json", "/api/puppy/messages", "/../etc/passwd"):
            c404, _, _ = _raw_http_request(port, "GET", bad_path)
            assert c404 == 404

        # 4. 非 GET 方法返回 405
        for bad_method in ("POST", "PUT", "DELETE", "PATCH"):
            c405, _, hdrs = _raw_http_request(port, bad_method, "/api/puppy/status")
            assert c405 == 405
            assert hdrs.get("allow") == "GET"

        # 5. sanitize_public_status 独立投影剥离未知敏感键
        stripped = sanitize_public_status({
            "version": "4.2.0.dev0",
            "active_form": "miko",
            "active_skin": "chibi_desk_v4",
            "health_ok": True,
            "latest_report_date": "D:\\secret\\2026-12-03.md",
            "open_commitments_count": 2,
            "chat_body": "should_be_dropped",
            "password": "should_be_dropped",
        })
        assert "chat_body" not in stripped and "password" not in stripped
        assert stripped["latest_report_date"] == ""  # 含路径非法日期被清零
    finally:
        bridge.stop_status_server(timeout=1.0)


# ---------------- 6. 自定义 links 协议白名单拦截非法协议 ----------------

def test_06_custom_links_protocol_whitelist(tmp_path):
    assert validate_hub_link("https://promise-hybrid-lite.web.app") == "https://promise-hybrid-lite.web.app"
    assert validate_hub_link("http://127.0.0.1:7210/audit") == "http://127.0.0.1:7210/audit"

    bad_urls = (
        "http://evil.example.com/phish",
        "http://192.168.1.20:7210/audit",
        "file:///C:/Windows/System32/calc.exe",
        "javascript:alert(1)",
        "cmd:calc.exe",
        "data:text/html,<script>alert(1)</script>",
        "",
    )
    for u in bad_urls:
        with pytest.raises(UnsafeExternalUrlError):
            validate_hub_link(u)

    raw_links = [
        {"id": "ok1", "label": "线上诺言", "url": "https://37nbt48zmo8efo7jnqv.traesite.cn/"},
        {"id": "ok2", "label": "Hybrid Lite", "url": "https://promise-hybrid-lite.web.app"},
        {"id": "ok3", "label": "GitHub", "url": "https://github.com/oTATo666"},
        {"id": "bad_http", "label": "BadHTTP", "url": "http://other-host.local/"},
        {"id": "bad_file", "label": "BadFile", "url": "file:///etc/passwd"},
        {"id": "bad_js", "label": "BadJS", "url": "javascript:alert(1)"},
        {"id": "bad_cmd", "label": "BadCmd", "url": "cmd:whoami"},
        {"id": "bad_data", "label": "BadData", "url": "data:text/plain,hi"},
    ]
    safe, rejected = sanitize_links(raw_links, campus_bridge_url="http://127.0.0.1:7210")
    safe_urls = [item["url"] for item in safe]
    assert "https://37nbt48zmo8efo7jnqv.traesite.cn/" in safe_urls
    assert "https://promise-hybrid-lite.web.app" in safe_urls
    assert "https://github.com/oTATo666" in safe_urls
    assert "http://127.0.0.1:7210/audit" in safe_urls
    assert len(rejected) == 5

    opened: list[str] = []
    bridge = PetBridge(tmp_path / "ud", on_open_url=lambda url: (opened.append(url) or True))
    assert bridge.hub_open_link("https://github.com/oTATo666")["ok"] is True
    assert bridge.hub_open_link("http://127.0.0.1:7210/audit")["ok"] is True
    assert bridge.hub_open_link("file:///C:/Windows/win.ini")["ok"] is False
    assert bridge.hub_open_link("javascript:alert(1)")["ok"] is False
    assert opened == ["https://github.com/oTATo666", "http://127.0.0.1:7210/audit"]


# ---------------- 7. 优雅退出 1s 内释放端口 ----------------

def test_07_graceful_shutdown_releases_port_within_1s():
    port = _pick_unused_port()
    srv = PuppyStatusServer(lambda: {"version": "4.2.0.dev0", "health_ok": True}, port=port)
    assert srv.start() is True
    assert srv.running is True

    code, _, _ = _raw_http_request(port, "GET", "/healthz")
    assert code == 200

    t0 = time.monotonic()
    stopped = srv.stop(timeout=1.0)
    elapsed = time.monotonic() - t0
    assert stopped is True
    assert srv.running is False
    assert elapsed < 1.0

    # 端口已释放，可立即重新绑定
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))


# ---------------- 8. 前端脚本零 innerHTML ----------------

def test_08_frontend_zero_unsafe_dom_apis_and_platform_hub_ui():
    js_path = REPO_ROOT / "app" / "pet_shell" / "ui" / "promise_tab.js"
    js_src = js_path.read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in js_src, f"promise_tab.js 禁止出现 {forbidden}"
    assert "textContent" in js_src
    assert "hub_refresh" in js_src and "hub_set_status_api_enabled" in js_src

    panel_html = (REPO_ROOT / "app" / "pet_shell" / "ui" / "panel.html").read_text(encoding="utf-8")
    assert "平台互联" in panel_html
    assert "chk-hub-status-api" in panel_html
    assert "btn-hub-refresh" in panel_html
    assert "hub-links-row" in panel_html
