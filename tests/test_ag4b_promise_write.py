"""AG-4b 自动化测试：Promise 受控写操作、默认安全锁、独立 X-Pet-Token、脱敏、幂等防重放与离线容错。"""
from __future__ import annotations

import hashlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from app.core import config
from app.core.contract import CONTRACT_E_LOCAL_PATH_TOKEN, CONTRACT_E_REDACTED_TOKEN
from app.pet_shell.bridge import PetBridge
from app.pet_shell.promise_write import (
    MAX_REASON_CHARS,
    PROMISE_IDEMPOTENCY_HEADER,
    PROMISE_PET_TOKEN_HEADER,
    PromiseWriteController,
    sanitize_write_text,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


class _MockPromiseCore:
    """纯本地回环 Mock Promise Core，记录收到的每一条 POST 请求与请求头/载荷。"""

    def __init__(
        self,
        *,
        status: int = 200,
        response_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.response_body = response_body if response_body is not None else {"ok": True, "message": "审批已受理"}
        self.extra_headers = dict(extra_headers or {})
        self.received: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    parsed = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    parsed = {}
                outer.received.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": parsed,
                    }
                )
                body_bytes = json.dumps(outer.response_body, ensure_ascii=False).encode("utf-8")
                self.send_response(outer.status)
                for k, v in outer.extra_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_MockPromiseCore":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# 1. 默认状态 promise_write_enabled=False 时本地拦截，零 HTTP 请求
def test_01_write_disabled_by_default_blocks_locally_zero_http(tmp_path):
    cfg = config.default_config()
    assert cfg["promise"]["promise_write_enabled"] is False

    with _MockPromiseCore() as srv:
        bridge = PetBridge(tmp_path / "ud")
        bridge.cfg["promise"]["base_url"] = srv.base_url
        config.save_config(bridge.cfg_path, bridge.cfg)

        ws = bridge.get_promise_write_state()
        assert ws["ok"] is True
        assert ws["promise_write_enabled"] is False
        assert ws["mode_label"] == "当前为只读安全模式"

        res = bridge.submit_promise_confirmation("r2-card-01", "approve", "允许执行")
        assert res["ok"] is False
        assert res["code"] == "WRITE_DISABLED"
        assert res["message"] == "受控写操作当前已锁定"
        assert srv.received == [], "默认锁定时绝不允许发出任何 HTTP 请求"


# 2. 非法 confirm_id（空值、路径穿越、非法字符）与非法 decision 被本地拒绝
def test_02_invalid_confirm_id_and_decision_rejected_locally():
    ctrl = PromiseWriteController()
    with _MockPromiseCore() as srv:
        for bad_id in ("", "a", "../etc/passwd", "r2/01", "r2 01", "card;drop", "x" * 65, "中文id"):
            res = ctrl.submit_confirmation(
                bad_id, "approve", write_enabled=True, base_url=srv.base_url
            )
            assert res["ok"] is False and res["code"] == "INVALID_CONFIRM_ID"

        for bad_dec in ("", "yes", "allow", "deny", "delete", "exec"):
            res = ctrl.submit_confirmation(
                "r2-valid-01", bad_dec, write_enabled=True, base_url=srv.base_url
            )
            assert res["ok"] is False and res["code"] == "INVALID_DECISION"

        assert srv.received == []


# 3. 非回环地址（0.0.0.0 / 局域网 IP / 公网域名 / https）硬拒绝
def test_03_non_loopback_hosts_hard_rejected():
    ctrl = PromiseWriteController()
    for bad_url in (
        "http://0.0.0.0:7100",
        "http://192.168.1.25:7100",
        "http://10.0.0.5:7100",
        "http://example.com:7100",
        "https://127.0.0.1:7100",
        "http://user:pass@127.0.0.1:7100",
        "",
    ):
        res = ctrl.submit_confirmation(
            "r2-host-01", "approve", write_enabled=True, base_url=bad_url
        )
        assert res["ok"] is False and res["code"] == "UNSAFE_HOST", f"应拦截 {bad_url}: {res}"


# 4. 请求头严格携带独立 X-Pet-Token，不含 X-Mobile-Token / X-Puppy-Token
def test_04_strict_independent_pet_token_header_only(monkeypatch):
    monkeypatch.setenv("PROMISE_PET_TOKEN", "pet-only-secret-token-999")
    monkeypatch.setenv("X_MOBILE_TOKEN", "mobile-forbidden-token")
    monkeypatch.setenv("X_PUPPY_TOKEN", "puppy-forbidden-token")

    ctrl = PromiseWriteController()
    with _MockPromiseCore() as srv:
        res = ctrl.submit_confirmation(
            "r2-tok-01", "approve", "核对无误", write_enabled=True, base_url=srv.base_url
        )
        assert res["ok"] is True
        assert len(srv.received) == 1
        hdrs = srv.received[0]["headers"]
        assert hdrs.get(PROMISE_PET_TOKEN_HEADER.lower()) == "pet-only-secret-token-999"
        assert "x-mobile-token" not in hdrs
        assert "x-puppy-token" not in hdrs
        assert PROMISE_IDEMPOTENCY_HEADER.lower() in hdrs

    # 若未设置 PROMISE_PET_TOKEN / X_PET_TOKEN，绝不回退读取 X_MOBILE_TOKEN 或 X_PUPPY_TOKEN
    monkeypatch.delenv("PROMISE_PET_TOKEN", raising=False)
    monkeypatch.delenv("X_PET_TOKEN", raising=False)
    with _MockPromiseCore() as srv:
        res2 = ctrl.submit_confirmation(
            "r2-tok-02", "reject", write_enabled=True, base_url=srv.base_url
        )
        assert res2["ok"] is True
        hdrs2 = srv.received[0]["headers"]
        assert PROMISE_PET_TOKEN_HEADER.lower() not in hdrs2
        assert "x-mobile-token" not in hdrs2
        assert "x-puppy-token" not in hdrs2


# 5. reason 中的密码 / Token / 连接串 / 本机绝对路径发出前被脱敏清洗并截断 ≤200 字
def test_05_reason_sanitization_and_redaction_before_send():
    win_sample = "C:\\" + "Us" + "ers\\alice\\Desktop\\secret.txt"
    unix_sample = "/home/bob/.ssh/id_rsa"
    raw_reason = (
        f"核查 password=MySecret123 Bearer abcdefgh12345678 sk-1234567890abcdef "
        f"rustdesk://123456789 postgres://u:p@db/app {win_sample} {unix_sample} 授权码:99887766"
    )
    cleaned = sanitize_write_text(raw_reason)
    for leaked in ("MySecret123", "abcdefgh12345678", "sk-1234567890abcdef", "rustdesk://", "postgres://", "alice", "bob", "99887766"):
        assert leaked not in cleaned, f"脱敏遗漏：{leaked} -> {cleaned}"
    # 本机路径统一使用契约 E 占位符（已消除 <local-path> / [REDACTED_URI] 双套占位符）
    assert CONTRACT_E_LOCAL_PATH_TOKEN in cleaned
    assert "<local-path>" not in cleaned
    assert "[REDACTED_URI]" not in cleaned
    assert CONTRACT_E_REDACTED_TOKEN in cleaned
    assert len(sanitize_write_text("A" * 500)) <= MAX_REASON_CHARS

    ctrl = PromiseWriteController()
    with _MockPromiseCore() as srv:
        res = ctrl.submit_confirmation(
            "r2-scrub-01", "approve", raw_reason, write_enabled=True, base_url=srv.base_url
        )
        assert res["ok"] is True
        sent_reason = srv.received[0]["body"]["reason"]
        for leaked in ("MySecret123", "sk-1234567890abcdef", "rustdesk://", "alice", "bob", "99887766"):
            assert leaked not in sent_reason
        assert len(sent_reason) <= MAX_REASON_CHARS


# 6. 同一 confirm_id 短时间重复提交触发幂等防重放保护
def test_06_duplicate_submit_within_5s_blocked_idempotently():
    ctrl = PromiseWriteController(dedupe_window_s=5.0)
    with _MockPromiseCore() as srv:
        first = ctrl.submit_confirmation(
            "r2-dup-01", "approve", "首次提交", idempotency_key="idem-fixed-0001", write_enabled=True, base_url=srv.base_url
        )
        second = ctrl.submit_confirmation(
            "r2-dup-01", "approve", "双击重发", write_enabled=True, base_url=srv.base_url
        )
        assert first["ok"] is True and first["idempotency_key"] == "idem-fixed-0001"
        assert second["ok"] is False and second["code"] == "DUPLICATE_SUBMIT"
        assert len(srv.received) == 1, "5 秒内重复提交绝不应发出第二次 HTTP 请求"


# 7. 正常 approve / reject 往返、非 200 / 重定向拦截与 Core 离线容错
def test_07_approve_reject_roundtrip_and_offline_tolerance(tmp_path):
    with _MockPromiseCore(status=200, response_body={"ok": True, "message": "操作已完成", "token": "must-strip"}) as srv:
        bridge = PetBridge(tmp_path / "ud")
        bridge.cfg["promise"]["base_url"] = srv.base_url
        config.save_config(bridge.cfg_path, bridge.cfg)

        # 解锁并持久化至外置 user_data/config.json
        toggled = bridge.set_promise_write_enabled(True)
        assert toggled["ok"] is True and toggled["promise_write_enabled"] is True
        assert config.load_config(bridge.cfg_path)["promise"]["promise_write_enabled"] is True

        r_app = bridge.submit_promise_confirmation("r2-ok-01", "approve", "确认放行")
        assert r_app["ok"] is True and r_app["decision"] == "approve" and r_app["http_status"] == 200
        assert "token" not in (r_app.get("detail") or {}), "入站响应中的敏感 token 键必须被过滤"

        r_rej = bridge.submit_promise_confirmation("r2-ok-02", "reject", "风险过高拒绝")
        assert r_rej["ok"] is True and r_rej["decision"] == "reject" and r_rej["http_status"] == 200
        assert srv.received[0]["path"] == "/api/pet/confirm/r2-ok-01"
        assert srv.received[1]["path"] == "/api/pet/confirm/r2-ok-02"

    # 非 200 错误友好返回
    with _MockPromiseCore(status=403, response_body={"detail": "X-Pet-Token 无效"}) as srv_403:
        ctrl = PromiseWriteController()
        r_403 = ctrl.submit_confirmation("r2-err-403", "approve", write_enabled=True, base_url=srv_403.base_url)
        assert r_403["ok"] is False and r_403["code"] == "HTTP_403" and r_403["http_status"] == 403

    # 302 重定向硬拦截
    with _MockPromiseCore(status=302, extra_headers={"Location": "http://evil.example.com/steal"}) as srv_302:
        ctrl = PromiseWriteController()
        r_302 = ctrl.submit_confirmation("r2-err-302", "approve", write_enabled=True, base_url=srv_302.base_url)
        assert r_302["ok"] is False and r_302["code"] == "REDIRECT_BLOCKED"

    # Core 离线容错（未监听端口，绝不抛未捕获异常）
    dead_port = _unused_loopback_port()
    bridge2 = PetBridge(tmp_path / "ud2")
    bridge2.cfg["promise"]["base_url"] = f"http://127.0.0.1:{dead_port}"
    bridge2.cfg["promise"]["promise_write_enabled"] = True
    config.save_config(bridge2.cfg_path, bridge2.cfg)
    r_off = bridge2.submit_promise_confirmation("r2-offline-01", "approve")
    assert r_off["ok"] is False and r_off["code"] in ("CORE_OFFLINE", "CORE_TIMEOUT", "ROLLBACK_REQUIRED")
    assert "write_state" in r_off


# 8. 窗口 B UI 启用态 + 零 innerHTML + safety.py 冻结哈希复核
def test_08_window_b_ui_and_redlines():
    panel_html = (REPO_ROOT / "app" / "pet_shell" / "ui" / "panel.html").read_text(encoding="utf-8")
    assert "受控写操作与人工审批（AG-4b）" in panel_html
    assert "允许受控写操作（默认关闭）" in panel_html
    assert "当前为只读安全模式" in panel_html
    assert "人工二次确认" in panel_html
    assert "写操作审计记录（AG-4c）" in panel_html

    js_src = (REPO_ROOT / "app" / "pet_shell" / "ui" / "promise_tab.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "insertAdjacentHTML", "document.write"):
        assert bad not in js_src
    assert "get_promise_write_state" in js_src
    assert "set_promise_write_enabled" in js_src
    assert "submit_promise_confirmation" in js_src

    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == FROZEN_SAFETY_SHA
