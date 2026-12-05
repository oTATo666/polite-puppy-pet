"""AG-4c 专项测试：JSONL 审计脱敏与哈希链、超时/失败三分支对账、X-Pet-Token 401 鉴权、报告导出与 5MB 轮转。"""
from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.pet_shell.bridge import PetBridge
from app.pet_shell.promise_write import PromiseWriteController
from app.pet_shell.runtime import _LocalAssetServer
from app.promise_bridge.audit_log import (
    GENESIS_HASH,
    LOCAL_PATH_TOKEN,
    SCHEMA_VERSION,
    PromiseWriteAuditLog,
    scan_for_sensitive_leaks,
    verify_hash_chain,
)
from app.promise_bridge.reconciler import (
    RECONCILE_STATUS_COMMITTED,
    RECONCILE_STATUS_NOT_APPLIED,
    RECONCILE_STATUS_ROLLBACK,
    PromiseWriteReconciler,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"

REQUIRED_AUDIT_FIELDS = {
    "schema_version",
    "ts_utc",
    "event_id",
    "request_id",
    "idempotency_key",
    "action",
    "stage",
    "status",
    "actor",
    "payload_sha256",
    "action_summary",
    "latency_ms",
    "error_code",
    "rollback_hint",
    "prev_hash",
}


class _TimeoutAndStatusMockCore:
    """Mock Promise Core：POST 超时阻塞，GET /api/pet/confirm/status 按指定策略响应对账查询。"""

    def __init__(self, *, post_delay_s: float = 0.6, status_responses: list[tuple[int, Any]]) -> None:
        self.post_delay_s = post_delay_s
        self.status_responses = list(status_responses)
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                outer.post_calls.append({"path": self.path, "raw": raw.decode("utf-8", errors="replace")})
                if outer.post_delay_s > 0:
                    time.sleep(outer.post_delay_s)
                body = json.dumps({"ok": True}).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                outer.get_calls.append(
                    {
                        "path": parsed.path,
                        "query": parse_qs(parsed.query),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                if outer.status_responses:
                    code, payload = outer.status_responses.pop(0)
                else:
                    code, payload = 500, {"error": "exhausted"}
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self) -> "_TimeoutAndStatusMockCore":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


# 1. 脱敏器安全测试：注入假 Token、密码、Windows/Unix 路径，断言落盘 JSONL 与导出报告 0 泄露
def test_01_audit_sanitizer_zero_leak_in_jsonl_and_exports(tmp_path):
    audit = PromiseWriteAuditLog(tmp_path)
    win_path = "C:\\" + "Us" + "ers\\secret_user\\Documents\\private.key"
    unix_path = "/home/secret_linux/.env"
    secret_raw_payload = {
        "raw_secret_body": "RAW_BODY_MUST_NEVER_PERSIST_998877",
        "password": "SuperSecretPassword123",
    }
    dirty_summary = (
        f"审批 X-Pet-Token=pet_secret_val_42 Bearer tok_abc123456789 "
        f"api_key=sk-1234567890abcdef password=PassWord999 secret=TopSecret88 "
        f"authorization=BasicXYZ {win_path} {unix_path}"
    )

    rec = audit.append(
        request_id="req-san-01",
        idempotency_key="idem-san-00000001",
        action="confirm.approve",
        stage="approval",
        status="approved",
        actor="human_ui",
        raw_payload=secret_raw_payload,
        action_summary=dirty_summary,
        rollback_hint={"api_key": "must_redact_key", "note": f"排查 {win_path} 与 {unix_path}"},
    )

    assert REQUIRED_AUDIT_FIELDS.issubset(rec.keys())
    assert rec["schema_version"] == SCHEMA_VERSION
    assert len(rec["action_summary"]) <= 120
    assert len(rec["payload_sha256"]) == 64

    jsonl_text = audit.audit_path.read_text(encoding="utf-8")
    assert scan_for_sensitive_leaks(jsonl_text) == []
    for forbidden in (
        "RAW_BODY_MUST_NEVER_PERSIST_998877",
        "SuperSecretPassword123",
        "pet_secret_val_42",
        "tok_abc123456789",
        "sk-1234567890abcdef",
        "PassWord999",
        "TopSecret88",
        "BasicXYZ",
        "secret_user",
        "secret_linux",
        "must_redact_key",
    ):
        assert forbidden not in jsonl_text, f"JSONL 审计日志泄露敏感串：{forbidden}"
    assert LOCAL_PATH_TOKEN in jsonl_text

    # 导出 .md 与 .json 报告并验证 0 敏感词且返回值不含本机绝对路径
    for fmt in ("md", "json"):
        exp = audit.export_report(fmt=fmt)
        assert exp["ok"] is True
        assert exp["filename"].endswith(f".{fmt}")
        assert str(tmp_path) not in json.dumps(exp, ensure_ascii=False)
        report_file = audit.exports_dir / exp["filename"]
        assert report_file.is_file()
        report_text = report_file.read_text(encoding="utf-8")
        assert scan_for_sensitive_leaks(report_text) == []
        for forbidden in ("pet_secret_val_42", "PassWord999", "secret_user", "secret_linux", "RAW_BODY_MUST_NEVER_PERSIST"):
            assert forbidden not in report_text


# 2. 超时与失败自动对账三分支测试：已落盘 / 未落盘 / 状态不明需回滚
def test_02_timeout_reconciler_three_branches(tmp_path):
    # 分支 A：写入超时 -> 对账确认远端已落盘 -> reconciled_committed + 幂等键锁定防重
    audit_a = PromiseWriteAuditLog(tmp_path / "branch_a")
    rec_a = PromiseWriteReconciler(audit_log=audit_a, max_retries=2, backoff_seq=(0.01, 0.01), sleep_fn=lambda _: None)
    ctrl_a = PromiseWriteController(read_timeout_s=0.15, audit_log=audit_a, reconciler=rec_a)
    with _TimeoutAndStatusMockCore(post_delay_s=0.5, status_responses=[(200, {"applied": True, "status": "committed"})]) as srv:
        res_a = ctrl_a.submit_confirmation(
            "r2-rec-a1", "approve", "超时间隙已生效", idempotency_key="idem-branch-a001",
            write_enabled=True, base_url=srv.base_url, pet_token="pet-test-tok"
        )
        assert res_a["ok"] is True
        assert res_a["code"] == "RECONCILED_COMMITTED"
        assert res_a["reconcile_status"] == RECONCILE_STATUS_COMMITTED
        assert res_a["safe_to_retry"] is False
        assert len(srv.get_calls) == 1
        assert srv.get_calls[0]["headers"].get("x-pet-token") == "pet-test-tok"

        # 同一幂等键再次提交必须被锁定拒绝（禁止重复写入）
        dup_a = ctrl_a.submit_confirmation(
            "r2-rec-a2", "approve", "误重发", idempotency_key="idem-branch-a001",
            write_enabled=True, base_url=srv.base_url
        )
        assert dup_a["ok"] is False and dup_a["code"] == "IDEMPOTENCY_KEY_LOCKED"

    recs_a = audit_a.read_records(limit=10)["items"]
    assert any(r["stage"] == "reconcile" and r["status"] == "reconciled_committed" and r["actor"] == "system_reconciler" for r in recs_a)

    # 分支 B：写入超时 -> 对账确认远端未落盘 -> reconciled_not_applied + 安全可重试
    audit_b = PromiseWriteAuditLog(tmp_path / "branch_b")
    rec_b = PromiseWriteReconciler(audit_log=audit_b, max_retries=2, backoff_seq=(0.01, 0.01), sleep_fn=lambda _: None)
    ctrl_b = PromiseWriteController(read_timeout_s=0.15, audit_log=audit_b, reconciler=rec_b)
    with _TimeoutAndStatusMockCore(post_delay_s=0.5, status_responses=[(404, {"applied": False, "status": "not_found"})]) as srv:
        res_b = ctrl_b.submit_confirmation(
            "r2-rec-b1", "approve", "未落盘可重试", idempotency_key="idem-branch-b001",
            write_enabled=True, base_url=srv.base_url
        )
        assert res_b["ok"] is False
        assert res_b["code"] == "RECONCILED_NOT_APPLIED"
        assert res_b["reconcile_status"] == RECONCILE_STATUS_NOT_APPLIED
        assert res_b["safe_to_retry"] is True
        assert ctrl_b.is_key_locked("idem-branch-b001") == ""

    recs_b = audit_b.read_records(limit=10)["items"]
    assert any(r["stage"] == "reconcile" and r["status"] == "reconciled_not_applied" for r in recs_b)

    # 分支 C：写入超时 -> 对账多次返回 500/不明状态（重试 2 次共 3 次尝试）-> rollback_required + 锁定 + 无路径 rollback_hint
    audit_c = PromiseWriteAuditLog(tmp_path / "branch_c")
    rec_c = PromiseWriteReconciler(audit_log=audit_c, max_retries=2, backoff_seq=(0.01, 0.01), sleep_fn=lambda _: None)
    ctrl_c = PromiseWriteController(read_timeout_s=0.15, audit_log=audit_c, reconciler=rec_c)
    with _TimeoutAndStatusMockCore(
        post_delay_s=0.5,
        status_responses=[(500, {"error": "db_lock"}), (503, {"error": "busy"}), (200, {"status": "ambiguous_half"})],
    ) as srv:
        res_c = ctrl_c.submit_confirmation(
            "r2-rec-c1", "approve", "不明状态", idempotency_key="idem-branch-c001",
            write_enabled=True, base_url=srv.base_url
        )
        assert res_c["ok"] is False
        assert res_c["code"] == "ROLLBACK_REQUIRED"
        assert res_c["reconcile_status"] == RECONCILE_STATUS_ROLLBACK
        assert res_c["safe_to_retry"] is False
        assert len(srv.get_calls) == 3, "首次 + 最多 2 次退避重试应共发起 3 次对账查询"
        assert ctrl_c.is_key_locked("idem-branch-c001") == RECONCILE_STATUS_ROLLBACK
        hint = res_c["rollback_hint"]
        assert isinstance(hint, dict) and hint.get("code") == "MANUAL_RECONCILE_REQUIRED"
        assert scan_for_sensitive_leaks(json.dumps(hint, ensure_ascii=False)) == []

    recs_c = audit_c.read_records(limit=10)["items"]
    assert any(r["stage"] == "reconcile" and r["status"] == "rollback_required" and r["rollback_hint"] for r in recs_c)


# 3. 审计与导出本机端点鉴权测试（仅 127.0.0.1 + 缺/错 X-Pet-Token 返回 401）
def test_03_audit_and_export_http_endpoints_require_pet_token(monkeypatch, tmp_path):
    monkeypatch.setenv("PROMISE_PET_TOKEN", "ag4c-pet-secret-token")
    bridge = PetBridge(tmp_path / "ud")
    bridge._promise_audit.append(
        request_id="req-http-01",
        idempotency_key="idem-http-12345678",
        action="confirm.approve",
        stage="execute",
        status="committed",
        actor="human_ui",
        action_summary="测试已提交记录",
    )

    ui_dir = REPO_ROOT / "app" / "pet_shell" / "ui"
    srv = _LocalAssetServer(
        ui_dir=ui_dir,
        skins_dir=tmp_path / "ud" / "skins",
        bundled_skins_dir=REPO_ROOT / "assets" / "bundled_skins",
        bridge_provider=lambda: bridge,
    )
    srv.start()
    try:
        assert srv._server is not None and srv._server.server_address[0] == "127.0.0.1"
        port = int(srv._server.server_address[1])

        def _req(method: str, path: str, headers: dict[str, str] | None = None, body: str = "") -> tuple[int, dict[str, Any]]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                hdrs = dict(headers or {})
                if body:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=body.encode("utf-8") if body else None, headers=hdrs)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                return int(resp.status), data
            finally:
                conn.close()

        # 缺 X-Pet-Token -> 401
        c1, d1 = _req("GET", "/api/promise/audit?limit=50&status=all")
        assert c1 == 401 and d1["code"] == "UNAUTHORIZED"

        c2, d2 = _req("POST", "/api/promise/audit/export", body='{"format":"md"}')
        assert c2 == 401 and d2["code"] == "UNAUTHORIZED"

        # 错误 X-Pet-Token -> 401
        c3, _ = _req("GET", "/api/promise/audit?limit=50&status=all", headers={"X-Pet-Token": "wrong-token"})
        assert c3 == 401

        # 正确 X-Pet-Token -> 200 返回倒序脱敏记录
        c4, d4 = _req("GET", "/api/promise/audit?limit=50&status=all", headers={"X-Pet-Token": "ag4c-pet-secret-token"})
        assert c4 == 200 and d4["ok"] is True and d4["total"] >= 1
        assert d4["items"][0]["idempotency_key"] == "idem-http-12345678"

        # 正确 X-Pet-Token 导出报告 -> 200 仅返回脱敏文件名，且追加 stage=export 审计记录
        c5, d5 = _req(
            "POST",
            "/api/promise/audit/export",
            headers={"X-Pet-Token": "ag4c-pet-secret-token"},
            body='{"format":"json","limit":50,"status":"all"}',
        )
        assert c5 == 200 and d5["ok"] is True
        assert d5["filename"].endswith(".json")
        assert str(tmp_path) not in json.dumps(d5, ensure_ascii=False)
        assert (bridge._promise_audit.exports_dir / d5["filename"]).is_file()

        c6, d6 = _req("GET", "/api/promise/audit?limit=10&status=all", headers={"X-Pet-Token": "ag4c-pet-secret-token"})
        assert c6 == 200 and d6["items"][0]["stage"] == "export"
    finally:
        srv.stop()


# 4. prev_hash 哈希链连续性校验 + 轮转归档（最多保留 10 份）+ UI 与 safety.py 红线
def test_04_hash_chain_continuity_rotation_and_redlines(tmp_path):
    audit = PromiseWriteAuditLog(tmp_path / "chain_ud")
    r1 = audit.append(
        request_id="req-1", idempotency_key="idem-0001", action="confirm.approve",
        stage="approval", status="approved", actor="human_ui", action_summary="第 1 条"
    )
    r2 = audit.append(
        request_id="req-1", idempotency_key="idem-0001", action="confirm.approve",
        stage="execute", status="committed", actor="human_ui", action_summary="第 2 条"
    )
    r3 = audit.append(
        request_id="req-2", idempotency_key="idem-0002", action="audit_export",
        stage="export", status="committed", actor="human_ui", action_summary="第 3 条"
    )

    assert r1["prev_hash"] == GENESIS_HASH
    raw_lines = [ln for ln in audit.audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_lines) == 3
    assert r2["prev_hash"] == hashlib.sha256(raw_lines[0].encode("utf-8")).hexdigest()
    assert r3["prev_hash"] == hashlib.sha256(raw_lines[1].encode("utf-8")).hexdigest()

    chk = verify_hash_chain(audit.audit_path)
    assert chk["ok"] is True and chk["count"] == 3 and chk["broken_index"] is None

    # 篡改中间一行后，链校验必须精准定位 broken_index=2
    tampered = list(raw_lines)
    tampered[1] = tampered[1].replace("第 2 条", "被篡改")
    audit.audit_path.write_text("\n".join(tampered) + "\n", encoding="utf-8")
    chk_bad = verify_hash_chain(audit.audit_path)
    assert chk_bad["ok"] is False and chk_bad["broken_index"] == 2

    # 轻量轮转测试：超过阈值自动归档且最多保留 10 份
    rot_audit = PromiseWriteAuditLog(tmp_path / "rot_ud", max_bytes=1024, max_archives=10)
    for i in range(45):
        rot_audit.append(
            request_id=f"req-r-{i}", idempotency_key=f"idem-rot-{i:04d}",
            action="confirm.approve", stage="execute", status="committed",
            actor="human_ui", action_summary=f"轮转测试记录 #{i} " + ("x" * 60),
        )
    archives = list(rot_audit.logs_dir.glob("promise_write_audit.*.jsonl"))
    assert 1 <= len(archives) <= 10

    # 窗口 B 折叠式审计面板 + 零 innerHTML + safety.py 零改动
    panel_html = (REPO_ROOT / "app" / "pet_shell" / "ui" / "panel.html").read_text(encoding="utf-8")
    assert 'id="promise-audit-details"' in panel_html
    assert "写操作审计记录（AG-4c）" in panel_html
    assert "一键导出脱敏报告" in panel_html
    assert "回滚提示卡片" in panel_html

    js_src = (REPO_ROOT / "app" / "pet_shell" / "ui" / "promise_tab.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "insertAdjacentHTML", "document.write"):
        assert bad not in js_src
    assert "get_promise_audit_logs" in js_src and "export_promise_audit_report" in js_src

    assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA
