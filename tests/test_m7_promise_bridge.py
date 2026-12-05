"""AG-4a 诺言只读协同桥 12 项核心门禁测试（T01, T02, T04, T06, T07, T09, T11, T12, T13, T14, T15, T18）。"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from app.core import config
from app.pet_shell.bridge import PetBridge
from app.pet_shell.chat_engine import ChatEngine
from app.promise_bridge import adapters, contract
from app.promise_bridge.client import PromiseClient
from app.promise_bridge.contract import (
    MAX_LIST_ITEMS,
    MAX_RESPONSE_BYTES,
    MAX_TEXT_CHARS,
    ApprovalCard,
    QuotaInfo,
    RouteNotAllowedError,
    Snapshot,
    TaskItem,
    UnsafeExternalUrlError,
    UnsafeHostError,
    validate_external_url,
    validate_readonly_path,
)
from app.promise_bridge.diff import LEVEL_L1, LEVEL_L2, LEVEL_L3, BridgeEvent, diff_snapshots
from app.promise_bridge.notify import PromiseNotifier
from app.promise_bridge.poller import OFFLINE_BACKOFF_SEQ, PromisePoller

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "promise"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


class _LoopbackMockServer:
    def __init__(self, handler_map: dict[str, tuple[int, Any, dict[str, str]]]) -> None:
        self.handler_map = handler_map
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(self.path)
                status, body, extra_headers = outer.handler_map.get(
                    self.path, (404, {"error": "not found"}, {})
                )
                raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                for k, v in extra_headers.items():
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


# ---------------- T01：默认关闭零线程零网络 + 无头 CLI 绝不启动 poller ----------------

def test_T01_disabled_by_default_zero_threads_zero_network_and_headless_cli(tmp_path):
    cfg = config.default_config()
    assert cfg["promise"]["enabled"] is False
    assert cfg["promise"]["web_url"] == "https://37nbt48zmo8efo7jnqv.traesite.cn/"

    with _LoopbackMockServer({"/healthz": (200, {"ok": True}, {})}) as srv:
        data_dir = tmp_path / "ud"
        bridge = PetBridge(data_dir)
        # 指向 mock 地址但保持 enabled=False
        bridge.cfg["promise"]["base_url"] = srv.base_url
        config.save_config(bridge.cfg_path, bridge.cfg)

        assert bridge.start_promise_poller() is False
        st = bridge.promise_status()
        assert st["enabled"] is False and st["running"] is False and st["state"] == "disabled"
        assert bridge.promise_refresh()["ok"] is False
        assert srv.requests == [], "enabled=False 时绝不允许发起任何网络请求"

    # 无头 CLI 绝不启动 poller 线程
    code = (
        "import threading; from app import main; "
        "assert main.main(['--version']) == 0; "
        "assert not any(t.name == 'ppn-promise-poller' for t in threading.enumerate())"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


# ---------------- T02：路由白名单运行时拦截 + 静态扫描 0 写路径 ----------------

def test_T02_route_whitelist_runtime_block_and_static_scan_zero_write_paths():
    for forbidden in (
        "/api/r2/resolve",
        "/api/approvals/approve",
        "/api/approvals/reject",
        "/api/tasks/dispatch",
        "/api/emergency/stop",
        "/healthz/../../etc/passwd",
        "healthz",
    ):
        with pytest.raises(RouteNotAllowedError):
            validate_readonly_path(forbidden)

    # 静态扫描 app/promise_bridge/ 只读协议与对账源码，0 处 resolve/approve/reject 写路由（排除纯 schema 枚举 audit_log.py）
    bridge_dir = REPO_ROOT / "app" / "promise_bridge"
    forbidden_re = re.compile(r"(resolve|approve|reject)", re.I)
    for py_file in sorted(bridge_dir.glob("*.py")):
        if py_file.name == "audit_log.py":
            continue
        src = py_file.read_text(encoding="utf-8")
        assert forbidden_re.search(src) is None, f"{py_file.name} 出现禁用写路由关键词"


# ---------------- T04：主机隔离、禁代理与禁重定向 ----------------

def test_T04_host_isolation_no_proxy_and_no_redirects(monkeypatch):
    for bad_host in ("http://192.168.1.10:7100", "http://example.com:7100", "https://127.0.0.1:7100", "file:///etc/hosts"):
        with pytest.raises(UnsafeHostError):
            PromiseClient(bad_host)

    # 设置失效系统代理，验证 http.client 仍直连回环（trust_env=False）
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with _LoopbackMockServer({
        "/healthz": (200, {"ok": True, "version": "1.5.0"}, {}),
        "/api/r2/pending-cards": (302, {}, {"Location": "http://evil.example.com/steal"}),
    }) as srv:
        client = PromiseClient(srv.base_url)
        data, err = client.get_json("/healthz")
        assert err is None and data["ok"] is True

        # 302 重定向必须被拦截拒绝（allow_redirects=False）
        redir_data, redir_err = client.get_json("/api/r2/pending-cards")
        assert redir_data is None and redir_err == "redirect_blocked:302"


# ---------------- T06：响应体 ≤256KB 硬上限 ----------------

def test_T06_response_body_hard_limit_256kb():
    spec = _load_fixture("oversize_sample.json")
    huge_payload = b'{"blob":"' + (b"A" * int(spec["http_body_bytes"])) + b'"}'
    assert len(huge_payload) > MAX_RESPONSE_BYTES

    with _LoopbackMockServer({"/healthz": (200, huge_payload, {})}) as srv:
        client = PromiseClient(srv.base_url)
        data, err = client.get_json("/healthz")
        assert data is None
        assert err is not None and err.startswith("response_too_large:")


# ---------------- T07：v1.5 / v3.0 适配与 VERSION_UNKNOWN 宽容降级 ----------------

def test_T07_adapters_v15_v30_and_unknown_version_degrade():
    v15 = _load_fixture("v15_sample.json")
    s15 = adapters.adapt_v15(
        health=v15["healthz"],
        pending_cards=v15["pending_cards"],
        quota=v15["quota"],
        tasks=v15["tasks"],
    )
    assert s15.online is True and s15.protocol_version == adapters.VERSION_V15
    assert len(s15.pending_cards) == 1 and s15.pending_cards[0].confirm_id == "r2-001"
    assert s15.quota.pill_severity == "amber" and len(s15.active_tasks) == 1

    v30 = _load_fixture("v30_sample.json")
    assert adapters.detect_protocol_version(v30["healthz"]) == adapters.VERSION_V30
    s30 = adapters.adapt_v30(snapshot_payload=v30["snapshot"])
    assert s30.online is True and s30.protocol_version == adapters.VERSION_V30
    assert len(s30.pending_cards) == 1 and s30.pending_cards[0].confirm_id == "v3-app-9"
    assert s30.quota.pill_severity == "green" and len(s30.recent_tasks) == 1

    # 未知版本 → VERSION_UNKNOWN 宽容降级且记录 warning
    mal = _load_fixture("malicious_sample.json")
    su = adapters.adapt_v15(
        health=mal["healthz"],
        pending_cards=mal["pending_cards"],
        quota=mal["quota"],
        tasks=mal["tasks"],
    )
    assert su.protocol_version == adapters.VERSION_UNKNOWN
    assert any("VERSION_UNKNOWN" in w for w in su.warnings)


# ---------------- T09：恶意负载清洗截断 + promise_tab.js 零 innerHTML ----------------

def test_T09_sanitization_truncation_and_promise_tab_zero_unsafe_dom():
    spec = _load_fixture("oversize_sample.json")
    huge_cards = {
        "cards": [
            {
                "confirm_id": f"c-{i}",
                "action": "X" * int(spec["text_len"]),
                "target_path_or_command": "Y" * int(spec["text_len"]),
                "risk_label": "R2",
            }
            for i in range(int(spec["list_len"]))
        ]
    }
    snap = adapters.adapt_v15(health={"version": "1.5"}, pending_cards=huge_cards, quota={}, tasks={})
    assert len(snap.pending_cards) == MAX_LIST_ITEMS
    assert len(snap.pending_cards[0].action) <= MAX_TEXT_CHARS
    assert len(snap.pending_cards[0].target_display) <= MAX_TEXT_CHARS

    # 控制字符被清除
    mal = _load_fixture("malicious_sample.json")
    smal = adapters.adapt_v15(health=mal["healthz"], pending_cards=mal["pending_cards"], quota=mal["quota"], tasks=mal["tasks"])
    assert "\x00" not in smal.pending_cards[0].confirm_id
    assert "\x00" not in smal.active_tasks[0].title

    # 静态扫描 promise_tab.js 严格 0 处危险 DOM API
    js_src = (REPO_ROOT / "app" / "pet_shell" / "ui" / "promise_tab.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "insertAdjacentHTML", "document.write"):
        assert bad not in js_src, f"promise_tab.js 禁止出现 {bad}"
    assert "textContent" in js_src


# ---------------- T11：纯函数差分与去重 ----------------

def test_T11_pure_diff_and_dedupe():
    s1 = Snapshot(
        online=True,
        pending_cards=(ApprovalCard("a1", "act", "t1", "R2"),),
        quota=QuotaInfo("正常", "green"),
        active_tasks=(TaskItem("t1", "build", "running"),),
    )
    # 相同帧 → 0 事件
    assert diff_snapshots(s1, s1) == []

    # 新增 R2 审批 + 额度跃迁 red + 任务失败
    s2 = Snapshot(
        online=True,
        pending_cards=(
            ApprovalCard("a1", "act", "t1", "R2"),
            ApprovalCard("a2", "deploy", "t2", "R2"),
        ),
        quota=QuotaInfo("告警", "red"),
        active_tasks=(),
        recent_tasks=(TaskItem("t1", "build", "failed"),),
    )
    evs = diff_snapshots(s1, s2)
    kinds = {(e.kind, e.level) for e in evs}
    assert ("approval_new", LEVEL_L1) in kinds
    assert ("quota_alert", LEVEL_L1) in kinds
    assert ("task_failed", LEVEL_L2) in kinds


# ---------------- T12：L1/L2/L3 分级、全屏免打扰、10s 合并、5min 冷却、每日 20 条上限 ----------------

def test_T12_notifier_levels_fullscreen_merge_cooldown_and_daily_cap():
    now_box = [1000.0]
    bubbles: list[str] = []
    toasts: list[tuple[str, str]] = []
    is_fs = [False]

    n = PromiseNotifier(
        merge_window_s=10.0,
        cooldown_s=300.0,
        daily_cap=20,
        respect_fullscreen=True,
        on_bubble=bubbles.append,
        on_toast=lambda t, m: toasts.append((t, m)),
        fullscreen_fn=lambda: is_fs[0],
        clock_fn=lambda: now_box[0],
        today_fn=lambda: date(2026, 12, 3),
    )

    # 1. 全屏免打扰：全部静默
    is_fs[0] = True
    r_fs = n.dispatch([BridgeEvent(LEVEL_L1, "approval_new", "k1", "t", "m")])
    assert r_fs["sent"] == 0 and r_fs["reason"] == "fullscreen_quiet"
    is_fs[0] = False

    # 2. L3 静默不弹窗；L2 仅气泡不 toast；L1 气泡 + toast
    assert n.dispatch([BridgeEvent(LEVEL_L3, "task_done", "k_l3", "t", "m")])["sent"] == 0
    assert n.dispatch([BridgeEvent(LEVEL_L2, "task_failed", "k_l2", "t", "m")])["sent"] == 1
    assert len(bubbles) == 1 and len(toasts) == 0
    assert n.dispatch([BridgeEvent(LEVEL_L1, "approval_new", "k_l1", "t", "m")])["sent"] == 1
    assert len(toasts) == 1

    # 3. 10s 内同类合并节流 + 5min 同键冷却
    now_box[0] += 5.0
    assert n.dispatch([BridgeEvent(LEVEL_L1, "approval_new", "k_l1_other", "t", "m")])["sent"] == 0
    now_box[0] += 20.0  # 超过 10s 合并窗，但仍在 300s 冷却内
    assert n.dispatch([BridgeEvent(LEVEL_L1, "approval_new", "k_l1", "t", "m")])["sent"] == 0

    # 4. 每日 20 条上限
    for i in range(25):
        now_box[0] += 400.0
        n.dispatch([BridgeEvent(LEVEL_L2, f"kind_{i}", f"key_{i}", "t", "m")])
    assert n._sent_today == 20


# ---------------- T13：自适应轮询 8s/30s、离线退避 30→60→120→300s、1s 内优雅退出 ----------------

def test_T13_poller_adaptive_intervals_backoff_and_graceful_stop():
    class _FakeClient:
        base_url = "http://127.0.0.1:7100"

        def __init__(self) -> None:
            self.seq: list[Snapshot] = []
            self.idx = 0

        def fetch_snapshot(self) -> Snapshot:
            snap = self.seq[min(self.idx, len(self.seq) - 1)]
            self.idx += 1
            return snap

    fc = _FakeClient()
    fc.seq = [
        Snapshot(online=True, pending_cards=(ApprovalCard("a1", "act", "t", "R2"),)),  # active → 8s
        Snapshot(online=True),  # idle → 30s
        Snapshot(online=False),  # fail 1 → 30s
        Snapshot(online=False),  # fail 2 → 60s
        Snapshot(online=False),  # fail 3 → 120s
        Snapshot(online=False),  # fail 4 → 300s
        Snapshot(online=False),  # fail 5 → 300s (cap)
    ]
    poller = PromisePoller(fc, active_interval_s=8.0, idle_interval_s=30.0, backoff_seq=OFFLINE_BACKOFF_SEQ)
    intervals = []
    for _ in range(len(fc.seq)):
        poller.poll_once()
        intervals.append(poller.last_interval_s)
    assert intervals == [8.0, 30.0, 30.0, 60.0, 120.0, 300.0, 300.0]

    # 启动后台线程并在 1s 内优雅停止
    assert poller.start() is True
    assert poller.running is True
    t0 = time.monotonic()
    stopped = poller.stop(timeout=1.0)
    elapsed = time.monotonic() - t0
    assert stopped is True and poller.running is False and elapsed < 1.0


# ---------------- T14：外链白名单校验 ----------------

def test_T14_external_url_whitelist(tmp_path):
    assert validate_external_url("https://37nbt48zmo8efo7jnqv.traesite.cn/").startswith("https://")
    assert validate_external_url("http://127.0.0.1:7100/dashboard") == "http://127.0.0.1:7100/dashboard"

    for dangerous in (
        "http://evil.example.com/",
        "http://192.168.1.5/",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "cmd:calc.exe",
        "data:text/html,<script>alert(1)</script>",
        "",
    ):
        with pytest.raises(UnsafeExternalUrlError):
            validate_external_url(dangerous)

    opened: list[str] = []
    bridge = PetBridge(tmp_path / "ud", on_open_url=lambda u: (opened.append(u) or True))
    assert bridge.promise_open_workbench()["ok"] is True
    assert opened == ["https://37nbt48zmo8efo7jnqv.traesite.cn/"]
    assert bridge.promise_open_workbench("javascript:alert(1)")["ok"] is False


# ---------------- T15：puppy_agent/ 隔离 + LLM 提示词零诺言数据 ----------------

def test_T15_puppy_agent_isolation_and_zero_promise_in_llm_prompt(tmp_path):
    pa_dir = REPO_ROOT / "puppy_agent"
    for py_file in pa_dir.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "promise_bridge" not in src, f"{py_file} 禁止 import 或引用 promise_bridge"

    captured: list[str] = []
    engine = ChatEngine(
        tmp_path / "ud",
        tier_call_fn=lambda _t, msgs, _to: (captured.append(json.dumps(msgs, ensure_ascii=False)) or ("好", {})),
    )
    engine.send("帮我理一下今天的计划", form="academy")
    assert len(captured) == 1
    for secret_tok in ("pending_cards", "codex-bar", "pill_severity", "r2-001", "PROMISE_QUOTA"):
        assert secret_tok not in captured[0]


# ---------------- T18：safety.py 冻结哈希 + AG-4b/4c 置灰占位 + 开关写回 config.json ----------------

def test_T18_safety_frozen_sha_and_ag4bc_disabled_placeholders_and_toggle(tmp_path):
    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"

    panel_html = (REPO_ROOT / "app" / "pet_shell" / "ui" / "panel.html").read_text(encoding="utf-8")
    assert "受控写操作与人工审批（AG-4b）" in panel_html and "写操作审计记录（AG-4c）" in panel_html
    assert "chk-promise-write-enabled" in panel_html and "promise_tab.js" in panel_html

    # 勾选开启/关闭 promise.enabled 原子写回 config.json 并即时启停 poller
    data_dir = tmp_path / "ud"
    bridge = PetBridge(data_dir)
    try:
        res_on = bridge.promise_set_enabled(True)
        assert res_on["ok"] is True and res_on["enabled"] is True
        assert config.load_config(bridge.cfg_path)["promise"]["enabled"] is True
        assert bridge.promise_status()["running"] is True

        res_off = bridge.promise_set_enabled(False)
        assert res_off["ok"] is True and res_off["enabled"] is False
        assert config.load_config(bridge.cfg_path)["promise"]["enabled"] is False
        assert bridge.promise_status()["running"] is False
    finally:
        bridge.stop_promise_poller(timeout=1.0)
