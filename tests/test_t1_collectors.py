"""T1 采集层测试：本地 mock HTTP server 真测网络层 + 7 坏样本门禁 + 事件/使用/脱敏。

不依赖真实诺言、不依赖 rembg/numpy。坏样本真正打在网络/扫描边界，而非 mock 掉核心逻辑。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.assistant import events
from app.assistant.collectors import base, fs_collector, promise_collector, usage_collector
from app.core import db


# ---------------- mock HTTP server ----------------

class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.request_log.append(self.path)
        routes = self.server.routes
        if self.path not in routes:
            self.send_response(404)
            self.end_headers()
            return
        status, body = routes[self.path]
        payload = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture()
def mock_promise():
    servers = []

    def _make(routes):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.routes = routes
        server.request_log = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        host, port = server.server_address
        return f"http://{host}:{port}", server

    yield _make
    for server in servers:
        server.shutdown()
        server.server_close()


def _online_routes(cards=None, quota=None):
    return {
        "/healthz": (200, {"status": "ok"}),
        "/api/r2/pending-cards": (200, {"cards": cards if cards is not None else []}),
        "/api/quota/codex-bar": (200, quota if quota is not None else {
            "pill_summary": "注意", "pill_severity": "amber", "has_estimated": True,
            "total_tokens_today": 12345, "total_cost_usd_today": 1.23,
        }),
        "/api/quota/preferences": (200, {"amber_threshold_pct": 70, "red_threshold_pct": 90}),
        "/api/tasks/live-analysis": (200, {"has_active_tasks": False, "active_tasks": [], "recent_tasks": []}),
    }


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------- 坏样本 ① 离线短路 ----------------

def test_promise_offline_short_circuit(mock_promise):
    url, server = mock_promise({"/healthz": (503, {})})
    result = promise_collector.collect_promise(base_url=url)
    assert result["online"] is False
    assert result["pending_cards"] == []
    assert server.request_log == ["/healthz"], "探活失败必须短路，不再请求其余接口"


def test_promise_connection_refused_no_crash():
    url = f"http://127.0.0.1:{_free_port()}"
    result = promise_collector.collect_promise(base_url=url, connect_timeout_s=0.5)
    assert result["online"] is False
    assert result["warnings"]


# ---------------- 坏样本 ② 设代理仍直连回环 ----------------

def test_promise_ignores_system_proxy(mock_promise, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    url, _ = mock_promise(_online_routes())
    result = promise_collector.collect_promise(base_url=url)
    assert result["online"] is True, "设系统代理后仍须直连回环成功（trust_env=False）"


# ---------------- 坏样本 ③ 未知字段静默忽略 ----------------

def test_promise_unknown_fields_ignored(mock_promise):
    cards = [{
        "confirm_id": "c1", "action": "archive", "target_path_or_command": "E:/proj/a.zip",
        "risk_label": "R1", "summary_sha256": "abcdef1234567890", "expires_at": "2026-11-30T10:00:00Z",
        "status": "pending", "brand_new_field": {"nested": [1, 2, 3]}, "another_unknown": "x",
    }]
    quota = {"pill_summary": "正常", "pill_severity": "green", "has_estimated": False,
             "total_tokens_today": 1, "total_cost_usd_today": 0, "future_field": 999}
    url, _ = mock_promise(_online_routes(cards=cards, quota=quota))
    result = promise_collector.collect_promise(base_url=url)
    assert result["online"] is True
    assert result["pending_cards"][0]["confirm_id"] == "c1"
    assert result["pending_cards"][0]["summary_sha256_8"] == "abcdef12"
    assert "brand_new_field" not in result["pending_cards"][0]


# ---------------- 坏样本 ④ 缺字段降级「未知」 ----------------

def test_promise_missing_fields_degrade(mock_promise):
    url, _ = mock_promise(_online_routes(cards=[{}], quota={}))
    result = promise_collector.collect_promise(base_url=url)
    card = result["pending_cards"][0]
    assert card["confirm_id"] == "未知"
    assert card["action"] == "未知"
    assert result["quota"]["pill_summary"] == "未知"
    assert result["warnings"], "缺字段必须写 warning"
    assert result["online"] is True


# ---------------- 坏样本 ⑤ 命令行脱敏（首词+总长） ----------------

def test_promise_command_desensitized(mock_promise):
    secret_cmd = "rm -rf /very/secret/path --token=abcdef"
    cards = [{"confirm_id": "c2", "action": "run", "target_path_or_command": secret_cmd,
              "risk_label": "R2", "summary_sha256": "0011223344556677", "expires_at": "x", "status": "pending"}]
    url, _ = mock_promise(_online_routes(cards=cards))
    result = promise_collector.collect_promise(base_url=url)
    display = result["pending_cards"][0]["target_display"]
    assert display.startswith("rm")
    assert f"len={len(secret_cmd)}" in display
    assert "/very/secret/path" not in display
    assert "--token=abcdef" not in display
    assert "-rf" not in display


# ---------------- 坏样本 ⑥ 海量 node_modules 5 秒内不计入 ----------------

def test_fs_skips_node_modules_fast(tmp_path):
    root = tmp_path / "proj"
    nm = root / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    for i in range(1500):
        (nm / f"f{i}.js").write_text("x", encoding="utf-8")
    real = root / "report.md"
    real.write_text("hello", encoding="utf-8")
    cfg = {"scan": {"roots": [str(root)], "ignore": ["node_modules"], "max_files_per_dir": 20000, "timeout_s": 5}}
    now = time.time()
    started = time.monotonic()
    result = fs_collector.scan(cfg, now - 3600, now + 3600)
    elapsed = time.monotonic() - started
    assert elapsed < 5, f"扫描须在 5 秒内完成，实际 {elapsed:.2f}s"
    assert result["truncated"] is False
    assert result["files_added"] == 1, "node_modules 文件不得计入改动"
    assert result["new_archives"] == []


# ---------------- 坏样本 ⑦ 超文件数上限熔断 ----------------

def test_fs_truncates_over_file_limit(tmp_path):
    root = tmp_path / "big"
    root.mkdir()
    for i in range(12):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    cfg = {"scan": {"roots": [str(root)], "ignore": [], "max_files_per_dir": 5, "timeout_s": 5}}
    now = time.time()
    result = fs_collector.scan(cfg, now - 3600, now + 3600)
    assert result["truncated"] is True
    assert any("上限" in w for w in result["warnings"])


# ---------------- 事件日志：写入/校验/聚合 ----------------

@pytest.fixture()
def conn(tmp_path):
    connection = db.init_db(tmp_path / "puppy.db")
    yield connection
    connection.close()


def test_record_and_aggregate_window(conn):
    now = datetime.now(timezone.utc)
    events.record_event(conn, "usage.call", "R0", "pet", {"route": "local"}, ts=now)
    events.record_event(conn, "usage.call", "R0", "pet", {"route": "cloud"}, ts=now)
    events.record_event(conn, "verify.done", "R0", "verifier", {}, ts=now - timedelta(hours=2))
    agg = events.aggregate_window(conn, now - timedelta(hours=1), now + timedelta(hours=1))
    assert agg["total"] == 2
    assert agg["by_type"]["usage.call"] == 2
    assert "verify.done" not in agg["by_type"], "窗口外事件不得计入"


def test_record_rejects_secret_key(conn):
    with pytest.raises(events.EventValidationError):
        events.record_event(conn, "x", "R0", "s", {"api_key": "sk-abcdefgh12345678"})
    with pytest.raises(events.EventValidationError):
        events.record_event(conn, "x", "R0", "s", {"nested": {"password": "hunter2"}})


def test_record_rejects_oversized_body(conn):
    with pytest.raises(events.EventValidationError):
        events.record_event(conn, "x", "R0", "s", {"content": "长" * (events.MAX_META_VALUE_CHARS + 1)})


def test_record_rejects_bad_risk(conn):
    with pytest.raises(events.EventValidationError):
        events.record_event(conn, "x", "R9", "s", {})


# ---------------- 使用统计 ----------------

def test_usage_no_data(conn):
    now = datetime.now(timezone.utc)
    result = usage_collector.summarize(conn, now - timedelta(hours=1), now + timedelta(hours=1))
    assert result["has_data"] is False
    assert result["total_calls"] == 0


def test_usage_counts_and_latency(conn):
    now = datetime.now(timezone.utc)
    events.record_event(conn, "usage.call", "R0", "pet", {"route": "local", "latency_ms": 100}, ts=now)
    events.record_event(conn, "usage.call", "R0", "pet", {"route": "cloud", "latency_ms": 300}, ts=now)
    events.record_event(conn, "usage.call", "R0", "pet", {"route": "cloud", "fallback": True, "latency_ms": 200}, ts=now)
    result = usage_collector.summarize(conn, now - timedelta(hours=1), now + timedelta(hours=1))
    assert result["has_data"] is True
    assert result["local_count"] == 1
    assert result["cloud_count"] == 2
    assert result["fallback_count"] == 1
    assert result["avg_latency_ms"] == 200.0


# ---------------- 脱敏与压缩包 ----------------

def test_path_tail_last_two_levels():
    assert base.path_tail("E:/a/b/c/d/file.zip") == "d/file.zip"
    assert base.path_tail("E:\\proj\\sub\\x.webp") == "sub/x.webp"
    assert base.desensitize_target("E:/proj/sub/a.zip") == "sub/a.zip"


def test_fs_new_archive_detected_and_desensitized(tmp_path):
    root = tmp_path / "proj" / "deep"
    root.mkdir(parents=True)
    (root / "交付包.zip").write_bytes(b"PK\x03\x04")
    cfg = {"scan": {"roots": [str(tmp_path / "proj")], "ignore": [], "max_files_per_dir": 20000, "timeout_s": 5}}
    now = time.time()
    result = fs_collector.scan(cfg, now - 3600, now + 3600)
    assert result["files_added"] == 1
    assert result["new_archives"] == ["deep/交付包.zip"]