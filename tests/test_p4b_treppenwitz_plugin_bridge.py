# -*- coding: utf-8 -*-
"""P4-B · Treppenwitz 外挂：插件 / Bridge / 面板契约与静态红线守卫。

- 子进程单测：mock ``subprocess.run``，校验 list argv、shell=False、CREATE_NO_WINDOW、timeout、UTF-8 解码；
- 集成：tmp_path 里放一个假 ``tw`` 包走真实子进程（隔离 TW_HOME），不碰真实 user_data 与 ~/.tw；
- Bridge：mock ``run_tw``，校验气泡克制提示与 Fail-Open；
- 静态红线：无 shell=True、冻结文件哈希不变、Bridge 方法在白名单内、插件文件名合规。
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from puppy_agent.core.plugin import CORE_VERSION, core_version_ok
from puppy_agent.core.runtime import AgentRuntime
from puppy_agent.plugins import treppenwitz as twmod

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATH = REPO_ROOT / "puppy_agent" / "plugins" / "treppenwitz.py"
UI_DIR = REPO_ROOT / "app" / "pet_shell" / "ui"
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"
FROZEN_GITATTRIBUTES_SHA = "4cb7f5d726ace8a7704f526ef5b0eeeb059d7d4d55cc647c22cc5705b65ceb95"
TW_METHODS = {"tw_status", "tw_log", "tw_spark", "tw_approve_list", "tw_approve_action", "tw_undo"}
TOOL_NAMES = {"tw_status", "tw_approve_list", "tw_log", "tw_spark", "tw_approve_action", "tw_undo"}


class _Recorder:
    """假 subprocess.run：记录 argv/kwargs，按预设返回。"""

    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0, raise_exc=None):
        self.calls: list[tuple[list, dict]] = []
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.raise_exc = raise_exc

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if self.raise_exc is not None:
            raise self.raise_exc
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, self.stderr)


def _point_to_tmp_env(monkeypatch, tmp_path: Path) -> Path:
    root = tmp_path / "twroot"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("TREPPENWITZ_PYTHON", sys.executable)
    monkeypatch.setenv("TREPPENWITZ_ROOT", str(root))
    return root


def _live_tw_module(monkeypatch, tmp_path: Path):
    """运行时按文件路径重新执行插件模块，Bridge/Runtime 用的是 sys.modules 里的那一份。

    补丁必须打在「活的」模块上；同时把 TW_HOME 指到临时目录、禁止真实子进程，
    保证任何测试路径都绝不触碰真实 ~/.tw。
    """
    live = importlib.import_module("puppy_agent.plugins.treppenwitz")
    monkeypatch.setenv("TW_HOME", str(tmp_path / "isolated_twhome"))

    def _forbidden_run(*_a, **_k):
        raise AssertionError("测试中不允许启动真实 tw 子进程")

    monkeypatch.setattr(live.subprocess, "run", _forbidden_run)
    return live


# ================================================================ 静态红线


def test_01_subprocess_call_static_red_lines():
    src = PLUGIN_PATH.read_text(encoding="utf-8")
    assert "shell=True" not in src
    assert PLUGIN_PATH.name.startswith("_") is False  # 插件文件名不得以 _ 开头
    for rel in ("app/pet_shell/bridge.py", "app/pet_shell/runtime.py"):
        assert "shell=True" not in (REPO_ROOT / rel).read_text(encoding="utf-8")

    tree = ast.parse(src)
    runs = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "run" and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"
    ]
    assert len(runs) == 1, "插件里只允许一个子进程出口 run_tw"
    call = runs[0]
    # 必须是 list argv（不允许字符串命令）
    assert call.args and not isinstance(call.args[0], ast.Constant)
    kw = {k.arg: k.value for k in call.keywords}
    assert isinstance(kw["shell"], ast.Constant) and kw["shell"].value is False
    assert "timeout" in kw
    assert isinstance(kw["encoding"], ast.Constant) and kw["encoding"].value == "utf-8"
    assert isinstance(kw["errors"], ast.Constant) and kw["errors"].value == "replace"
    assert "CREATE_NO_WINDOW" in ast.get_source_segment(src, kw["creationflags"])

    # 绝不直写 tw.db：不导入 sqlite，代码字符串里不出现 tw.db / ~/.tw（文档字符串除外）
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("sqlite") for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert "sqlite" not in (node.module or "")
    body = tree.body[0]
    assert isinstance(body, ast.Expr) and isinstance(body.value, ast.Constant)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node is not body.value:
            for needle in ("tw.db", "/.tw", "\\.tw", "sqlite3.connect"):
                assert needle not in node.value


def test_02_frozen_files_untouched():
    assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA
    assert hashlib.sha256((REPO_ROOT / ".gitattributes").read_bytes()).hexdigest() == FROZEN_GITATTRIBUTES_SHA


def test_03_bridge_methods_registered_in_whitelist():
    from app.pet_shell.bridge import PetBridge
    from app.pet_shell.runtime import ALLOWED_BRIDGE_METHODS

    assert TW_METHODS <= ALLOWED_BRIDGE_METHODS
    for name in TW_METHODS:
        assert callable(getattr(PetBridge, name, None)), name


def test_04_plugin_discovered_and_loaded_by_runtime(tmp_path):
    rt = AgentRuntime(REPO_ROOT / "puppy_agent" / "plugins", tmp_path / "agent_data")
    assert PLUGIN_PATH in rt.discover()
    res = rt.load_plugin(PLUGIN_PATH)
    assert res["ok"] is True and res["plugin"] == "treppenwitz" and res["tools"] == 6
    assert {s.name for s in rt.registry.list()} == TOOL_NAMES
    inst = rt.registry.plugins["treppenwitz"]
    assert inst.manifest.id == "treppenwitz"
    assert inst.manifest.min_core_version == "1.1.0"
    assert core_version_ok(inst.manifest.min_core_version, CORE_VERSION)
    by_name = {s.name: s for s in rt.registry.list()}
    assert by_name["tw_status"].risk.value == "low" and by_name["tw_status"].idempotent is True
    assert by_name["tw_approve_list"].risk.value == "low"
    assert by_name["tw_log"].risk.value == "medium" and by_name["tw_spark"].risk.value == "medium"
    assert by_name["tw_approve_action"].risk.value == "medium"
    assert by_name["tw_undo"].risk.value == "high" and by_name["tw_undo"].destructive is True
    for spec in by_name.values():
        assert spec.plugin_id == "treppenwitz" and spec.timeout_s >= 6


def test_05_panel_tab_and_zero_html_js():
    panel = (UI_DIR / "panel.html").read_text(encoding="utf-8")
    assert 'data-tab="treppenwitz"' in panel
    assert 'id="pane-treppenwitz"' in panel
    assert 'window.__ppnLoadTreppenwitzTab' in panel
    assert '<script src="treppenwitz_tab.js"></script>' in panel
    for anchor in ('id="tw-input"', 'id="btn-tw-log"', 'id="btn-tw-spark"', 'id="tw-approve-list"', 'id="tw-events-table"'):
        assert anchor in panel

    js = (UI_DIR / "treppenwitz_tab.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert bad not in js
    for method in TW_METHODS:
        assert method in js
    used_ids = set(re.findall(r'getElementById\("([^"]+)"\)', js))
    assert used_ids
    assert used_ids <= set(re.findall(r'id="([^"]+)"', panel))


# ================================================================ 子进程通道（mock subprocess.run）


def test_10_run_tw_list_argv_flags_and_utf8_decode(monkeypatch, tmp_path):
    root = _point_to_tmp_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TW_HOME", str(tmp_path / "isolated_twhome"))
    rec = _Recorder(stdout='{"ok": true, "pending_id": 3, "source": "puppy", "error": "中文"}\n')
    monkeypatch.setattr(twmod.subprocess, "run", rec)

    res = twmod.tw_log("  --force 看起来像选项  ")
    assert res["ok"] is True and res["pending_id"] == 3 and res["available"] is True and res["returncode"] == 0
    assert res["error"] == "中文"  # UTF-8 解码（ensure_ascii=False 的输出）
    cmd, kw = rec.calls[0]
    assert cmd == [sys.executable, "-m", "tw", "log", "--source", "puppy", "--json", "--", "--force 看起来像选项"]
    assert kw["shell"] is False
    assert kw["timeout"] == twmod.TW_TIMEOUT_S
    assert kw["encoding"] == "utf-8" and kw["errors"] == "replace"
    assert kw["input"] == ""  # 非交互：子进程 stdin 立即 EOF
    assert kw["capture_output"] is True
    assert kw["cwd"] == str(root)
    # env：复制宿主环境并剥离 PYTHONHOME / PYTHONPATH（保留 TW_HOME）
    assert isinstance(kw["env"], dict)
    assert "PYTHONHOME" not in kw["env"] and "PYTHONPATH" not in kw["env"]
    assert kw["env"]["TW_HOME"] == os.environ["TW_HOME"]
    assert kw["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32":
        assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_10b_run_tw_env_strips_pythonhome_pythonpath_case_insensitive(monkeypatch, tmp_path):
    _point_to_tmp_env(monkeypatch, tmp_path)
    monkeypatch.setenv("PYTHONHOME", r"C:\Host\BadPython")
    monkeypatch.setenv("PYTHONPATH", r"C:\Host\SitePackages")
    monkeypatch.setenv("pythonhome", r"C:\Host\BadPython2")  # Windows 环境变量名不区分大小写
    monkeypatch.setenv("TW_HOME", str(tmp_path / "isolated_twhome"))
    rec = _Recorder(stdout='{"ok": true}')
    monkeypatch.setattr(twmod.subprocess, "run", rec)

    assert twmod.tw_status()["ok"] is True
    env = rec.calls[0][1]["env"]
    assert env == {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONHOME", "PYTHONPATH")}
    assert env["TW_HOME"] == str(tmp_path / "isolated_twhome")


def test_11_run_tw_parses_list_error_nonjson(monkeypatch, tmp_path):
    _point_to_tmp_env(monkeypatch, tmp_path)
    rec = _Recorder(stdout='[{"id": 1, "human_summary": "規則 #1"}]\n')
    monkeypatch.setattr(twmod.subprocess, "run", rec)
    res = twmod.tw_approve_list()
    assert res["ok"] is True and res["rules"] == [{"id": 1, "human_summary": "規則 #1"}]
    assert "result" not in res
    assert rec.calls[0][0][-2:] == ["approve", "--list-json"]

    rec.stdout = '{"ok": false, "error": "rule #7 not found"}'
    rec.returncode = 1
    rec.stderr = "Traceback (most recent call last): C:\\Users\\alice\\secret.py"
    res = twmod.tw_approve_action(7, "approve")
    assert res["ok"] is False and res["available"] is True and res["returncode"] == 1
    assert res["error"] == "rule #7 not found"
    # 原始 stderr 绝不透传到返回值
    assert "stderr_tail" not in res and "stdout_tail" not in res
    assert "Traceback" not in res["error"] and "alice" not in res["error"]

    rec.stdout, rec.stderr, rec.returncode = "plain text, not json", "", 0
    res = twmod.tw_status()
    assert res["ok"] is False and res["available"] is True
    assert "%s" not in res["error"] and "tw status" in res["error"]
    assert "stdout_tail" not in res and "stderr_tail" not in res

    # 多行垃圾 + 最后一行恰好是合法 JSON：严格整体解析必须拒绝（不再取最后一行掩盖问题）
    rec.stdout, rec.stderr, rec.returncode = 'garbage line\n{"ok": true}\n', "", 0
    res = twmod.tw_status()
    assert res["ok"] is False and "tw status" in res["error"]
    assert "stdout_tail" not in res and "stderr_tail" not in res

    # 空输出 + 非零退出码（argparse 用法错误只写 stderr）同样是结构化错误
    rec.stdout, rec.stderr, rec.returncode = "", "usage: tw approve ...", 2
    res = twmod.tw_status()
    assert res["ok"] is False and res["returncode"] == 2 and res["error"] == "tw status 输出不是合法 JSON"


def test_12_run_tw_timeout_oserror_and_missing_interpreter(monkeypatch, tmp_path):
    _point_to_tmp_env(monkeypatch, tmp_path)
    rec = _Recorder(raise_exc=subprocess.TimeoutExpired(cmd=["x"], timeout=5))
    monkeypatch.setattr(twmod.subprocess, "run", rec)
    res = twmod.tw_status()
    assert res["ok"] is False and res["available"] is True and "超时" in res["error"] and res["timeout_s"] == 5

    rec.raise_exc = OSError("boom")
    res = twmod.tw_status()
    assert res["ok"] is False and res["available"] is False and "无法启动" in res["error"]

    # 解释器不存在：优雅返回不可用，且根本不启动子进程
    rec.raise_exc = None
    rec.calls.clear()
    monkeypatch.setenv("TREPPENWITZ_PYTHON", str(tmp_path / "nope" / "python.exe"))
    res = twmod.tw_undo(1)
    assert res == {"ok": False, "available": False, "error": res["error"]}
    assert "不存在" in res["error"]
    assert rec.calls == []
    # 工作目录不存在同样不可用
    _point_to_tmp_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TREPPENWITZ_ROOT", str(tmp_path / "missing_root"))
    assert twmod.resolve_tw_env()["ok"] is False


def test_13_helpers_build_exact_argv_and_validate_input(monkeypatch, tmp_path):
    _point_to_tmp_env(monkeypatch, tmp_path)
    rec = _Recorder(stdout='{"ok": true}')
    monkeypatch.setattr(twmod.subprocess, "run", rec)

    twmod.tw_approve_action("2", "APPROVE")
    twmod.tw_approve_action(2, "approve", force=True)
    twmod.tw_approve_action(2, "reject", reason="  too   noisy ")
    twmod.tw_undo()
    twmod.tw_undo("5")
    twmod.tw_spark("半个点子")
    argvs = [c[0][3:] for c in rec.calls]
    assert argvs == [
        ["approve", "2", "--yes", "--json"],
        ["approve", "2", "--yes", "--json", "--force"],
        ["approve", "2", "--reject", "--json", "--reason=too noisy"],
        ["undo", "--json"],
        ["undo", "5", "--json"],
        ["spark", "--source", "puppy", "--json", "--", "半个点子"],
    ]

    rec.calls.clear()
    assert twmod.tw_approve_action("x", "approve")["ok"] is False
    assert twmod.tw_approve_action(1, "delete")["ok"] is False
    assert twmod.tw_undo("abc")["ok"] is False
    assert twmod.tw_log("   ")["ok"] is False
    assert twmod.tw_spark("")["ok"] is False
    assert twmod.tw_log("长" * (twmod.TW_MAX_TEXT_LEN + 1))["ok"] is False
    assert rec.calls == []


def test_13b_reason_dash_prefix_is_single_token_and_blank_ignored(monkeypatch, tmp_path):
    """``--reason`` 一律走单 token ``--reason=<text>``：以 ``-`` 开头的正文不会被 argparse 当成新选项。"""
    _point_to_tmp_env(monkeypatch, tmp_path)
    rec = _Recorder(stdout='{"ok": true}')
    monkeypatch.setattr(twmod.subprocess, "run", rec)

    assert twmod.tw_approve_action(2, "reject", reason="--force")["ok"] is True
    assert rec.calls[-1][0][3:] == ["approve", "2", "--reject", "--json", "--reason=--force"]
    assert twmod.tw_approve_action(2, "reject", reason="-x")["ok"] is True
    assert rec.calls[-1][0][3:] == ["approve", "2", "--reject", "--json", "--reason=-x"]
    # 纯空白理由：忽略，绝不传空 --reason
    rec.calls.clear()
    assert twmod.tw_approve_action(2, "reject", reason="   ")["ok"] is True
    assert rec.calls[-1][0][3:] == ["approve", "2", "--reject", "--json"]
    # 换行压缩为单空格，且截断到 200 字
    assert twmod.tw_approve_action(2, "reject", reason="a\nb" + "x" * 300)["ok"] is True
    tail = rec.calls[-1][0][-1]
    assert tail.startswith("--reason=a b") and len(tail) == len("--reason=") + 200


def test_13c_bool_and_non_positive_ids_blocked_before_subprocess(monkeypatch, tmp_path):
    _point_to_tmp_env(monkeypatch, tmp_path)
    rec = _Recorder(stdout='{"ok": true}')
    monkeypatch.setattr(twmod.subprocess, "run", rec)

    for bad in (True, False, 0, -1, "-1", 0.0):
        assert twmod.tw_approve_action(bad, "approve")["ok"] is False, bad
        assert twmod.tw_approve_action(bad, "reject")["ok"] is False, bad
        assert twmod.tw_undo(bad)["ok"] is False, bad
    assert twmod.tw_approve_action(None, "approve")["ok"] is False
    assert rec.calls == []  # 拦截时零子进程调用

    # 合法 ID 不受影响（字符串与浮点整数仍收敛为正整数）
    assert twmod.tw_approve_action("3", "approve")["ok"] is True
    assert rec.calls[-1][0][3:5] == ["approve", "3"]
    assert twmod.tw_undo(7)["ok"] is True and rec.calls[-1][0][3:] == ["undo", "7", "--json"]


# ================================================================ Bridge


def _fake_run_tw(calls: list, docs: dict):
    def fake(args, **_kw):
        calls.append(list(args))
        if args[0] == "approve" and "--list-json" not in args:
            if "approve" in docs:  # 显式模拟 tw 回传的 action 字段
                return dict(docs["approve"])
            return {"ok": True, "rule_id": int(args[1])}  # 旧版 tw：不回传 action
        return dict(docs.get(args[0], {"ok": True}))
    return fake


def test_20_bridge_tw_methods_and_restrained_bubble(tmp_path, monkeypatch):
    from app.pet_shell.bridge import PetBridge

    live = _live_tw_module(monkeypatch, tmp_path)
    bubbles: list[str] = []
    bridge = PetBridge(tmp_path / "ud", on_pet_bubble=bubbles.append)
    calls: list = []
    docs = {
        "status": {"ok": True, "shadow_ready": 2, "shadow_total": 3, "schema_version": 1},
        "log": {"ok": True, "pending_id": 4},
        "spark": {"ok": True, "raw_id": 9},
        "undo": {"ok": True, "undone_event_id": 11},
    }
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, docs))

    assert bridge.tw_status()["shadow_ready"] == 2
    assert bubbles == ["台阶温室里有 2 条规则养好了，可以去看看～"]
    bridge.tw_status()  # 数量没增加 → 不再刷屏
    docs["status"]["shadow_ready"] = 1
    bridge.tw_status()  # 数量减少 → 也不提示
    assert len(bubbles) == 1
    docs["status"]["shadow_ready"] = 3
    bridge.tw_status()
    assert len(bubbles) == 2 and "3 条" in bubbles[-1]

    assert bridge.tw_approve_list()["ok"] is True
    assert bridge.tw_log("卡住了")["pending_id"] == 4
    assert bubbles[-1] == "已记下这次挫折"
    assert bridge.tw_spark("点子")["raw_id"] == 9
    assert bridge.tw_approve_action(2, "approve", force=True)["rule_id"] == 2
    assert bubbles[-1] == "已批准规则 #2"
    assert bridge.tw_approve_action(3, "reject", reason="noisy")["ok"] is True
    assert bubbles[-1] == "已拒绝规则 #3"
    # 气泡文案：tw 回传 action 时以其为准，否则按调用参数（大小写 / 空白不敏感）判断
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, {}))  # 旧版 tw：不回传 action
    assert bridge.tw_approve_action(4, " approve ")["ok"] is True
    assert bubbles[-1] == "已批准规则 #4"
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, {
        "approve": {"ok": True, "action": "approved", "rule_id": 5},
    }))
    assert bridge.tw_approve_action(5, " reject ")["ok"] is True
    assert bubbles[-1] == "已批准规则 #5"
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, {}))
    assert bridge.tw_approve_action(6, " APPROVE ")["ok"] is True
    assert bubbles[-1] == "已批准规则 #6"
    assert bridge.tw_approve_action(7, "Reject")["ok"] is True
    assert bubbles[-1] == "已拒绝规则 #7"
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, docs))  # 恢复 undo 的预设返回
    assert bridge.tw_undo(11)["undone_event_id"] == 11
    assert bubbles[-1] == "已撤销事件 #11"
    assert calls == [
        ["status", "--json"], ["status", "--json"], ["status", "--json"], ["status", "--json"],
        ["approve", "--list-json"],
        ["log", "--source", "puppy", "--json", "--", "卡住了"],
        ["spark", "--source", "puppy", "--json", "--", "点子"],
        ["approve", "2", "--yes", "--json", "--force"],
        ["approve", "3", "--reject", "--json", "--reason=noisy"],
        ["approve", "4", "--yes", "--json"],
        ["approve", "5", "--reject", "--json"],
        ["approve", "6", "--yes", "--json"],
        ["approve", "7", "--reject", "--json"],
        ["undo", "11", "--json"],
    ]


def test_21_bridge_fail_open_returns_structured_error_no_bubble(tmp_path, monkeypatch):
    from app.pet_shell.bridge import PetBridge

    bubbles: list[str] = []

    def exploding_bubble(_text: str) -> None:
        raise RuntimeError("bubble broken")

    bridge = PetBridge(tmp_path / "ud", on_pet_bubble=exploding_bubble)
    live = _live_tw_module(monkeypatch, tmp_path)
    monkeypatch.setattr(live, "run_tw", lambda args, **_k: {"ok": False, "available": False, "error": "未安装"})
    assert bridge.tw_status() == {"ok": False, "available": False, "error": "未安装"}
    assert bridge.tw_log("x")["ok"] is False
    assert bridge.tw_approve_action(1, "approve")["ok"] is False
    assert bridge.tw_undo()["ok"] is False
    assert bubbles == []
    # 气泡回调抛异常也不影响成功结果
    monkeypatch.setattr(live, "run_tw", lambda args, **_k: {"ok": True, "shadow_ready": 1})
    assert bridge.tw_status()["ok"] is True


# ================================================================ 集成：假 tw 包 + 真实子进程


_FAKE_TW_MAIN = r'''
import json, os, sys, time
args = sys.argv[1:]
stdin_eof = sys.stdin.read() == ""
cmd = args[0] if args else ""
def emit(obj, code=0):
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    sys.exit(code)
if cmd == "hang":
    time.sleep(30)
if cmd == "nonjson":
    print("plain text")
    sys.exit(0)
if cmd == "fail":
    emit({"ok": False, "error": "boom"}, 1)
if cmd == "status":
    emit({"schema_version": 1, "shadow_ready": 2, "shadow_total": 2,
          "rules_by_status": {"shadow": 2}, "pending_new": 1,
          "ferment": {"raw_new": 1, "seeds_fermenting": 0, "seeds_compost": 0},
          "config_warning": None, "tw_home": os.environ.get("TW_HOME", ""),
          "recent_events": [{"id": 1, "ts": "2026-12-09T00:00:00+00:00", "rule_id": None,
                             "kind": "fired", "undoable": True}]})
if cmd == "approve" and "--list-json" in args:
    emit([{"id": 2, "version": 1, "parent_id": None, "status": "shadow",
           "human_summary": "規則 #2：中文摘要", "upgrade_diff": None,
           "spark": None, "failure_snapshot": None,
           "shadow_stats": {"hits": 0, "distinct_days": 0, "exec_errors": 0, "would_skip_hits": 0,
                            "would_refuse_hits": 0, "ready": False, "min_hits": 3, "min_days": 2}}])
emit({"ok": True, "argv": args, "stdin_eof": stdin_eof, "cwd": os.getcwd()})
'''


def _install_fake_tw(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "twroot"
    (root / "tw").mkdir(parents=True)
    (root / "tw" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tw" / "__main__.py").write_text(_FAKE_TW_MAIN, encoding="utf-8")
    monkeypatch.setenv("TREPPENWITZ_PYTHON", sys.executable)
    monkeypatch.setenv("TREPPENWITZ_ROOT", str(root))
    monkeypatch.setenv("TW_HOME", str(tmp_path / "isolated_twhome"))
    return root


def test_30_real_subprocess_roundtrip_with_fake_tw(tmp_path, monkeypatch):
    root = _install_fake_tw(tmp_path, monkeypatch)

    st = twmod.tw_status()
    assert st["ok"] is True and st["schema_version"] == 1 and st["shadow_ready"] == 2
    assert st["tw_home"] == str(tmp_path / "isolated_twhome")  # TW_HOME 透传，绝不落到 ~/.tw
    assert st["recent_events"][0]["undoable"] is True

    listed = twmod.tw_approve_list()
    assert listed["ok"] is True and listed["rules"][0]["human_summary"] == "規則 #2：中文摘要"

    logged = twmod.tw_log("--中文 倾诉\n第二行")
    assert logged["ok"] is True and logged["stdin_eof"] is True  # 非交互：stdin 立即 EOF
    assert logged["argv"] == ["log", "--source", "puppy", "--json", "--", "--中文 倾诉 第二行"]
    assert logged["cwd"] == str(root)
    sparked = twmod.tw_spark("第一行\n第二行")
    assert sparked["argv"][-1] == "第一行\n第二行"  # 灵感保留换行

    forced = twmod.tw_approve_action(2, "approve", force=True)
    assert forced["argv"][-1] == "--force"
    rej = twmod.tw_approve_action(2, "reject", reason="太吵")
    assert rej["argv"][-1] == "--reason=太吵"  # 单 token，正文不会被 argparse 当成选项

    bad = twmod.run_tw(["fail"])
    assert bad["ok"] is False and bad["error"] == "boom" and bad["returncode"] == 1
    assert twmod.run_tw(["nonjson"])["ok"] is False
    slow = twmod.run_tw(["hang"], timeout_s=0.5)
    assert slow["ok"] is False and slow["available"] is True and "超时" in slow["error"]


@pytest.mark.skipif(not Path(twmod.DEFAULT_TW_PYTHON).is_file(), reason="本机未安装 Treppenwitz 环境")
def test_31_real_tw_p4a_contract_isolated_home(tmp_path, monkeypatch):
    """P4-A ↔ P4-B 契约核验：真实 tw，但 TW_HOME 指向临时目录，绝不触碰 ~/.tw。"""
    home = tmp_path / "twhome"
    monkeypatch.setenv("TW_HOME", str(home))
    monkeypatch.delenv("TREPPENWITZ_PYTHON", raising=False)
    monkeypatch.delenv("TREPPENWITZ_ROOT", raising=False)

    res = twmod.tw_status()
    assert res["ok"] is True and res["schema_version"] == 1
    assert {"rules_by_status", "pending_new", "shadow_total", "shadow_ready",
            "ferment", "recent_events", "config_warning"} <= set(res)
    logged = twmod.tw_log("契约核验：--force 不是选项")
    assert logged["ok"] is True and logged["source"] == "puppy" and isinstance(logged["pending_id"], int)
    assert twmod.tw_approve_list()["rules"] == []
    undone = twmod.tw_undo()
    assert undone["ok"] is False and undone["returncode"] == 1 and undone["error"]
    assert (home / "tw.db").is_file()  # 落在隔离目录，而非 ~/.tw


def _tw_cli(argv: list, home: Path) -> subprocess.CompletedProcess:
    """测试夹具：直接用 Treppenwitz 自己的解释器跑 ``tw`` CLI（绝不直写 tw.db）。"""
    return subprocess.run(
        [twmod.DEFAULT_TW_PYTHON, "-m", "tw", *argv],
        cwd=twmod.DEFAULT_TW_ROOT,
        env={**os.environ, "TW_HOME": str(home)},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _add_shadow_rule(home: Path, tmp_path: Path, argv0: str) -> None:
    """经 ``tw rule add`` 建一条 shadow backup 规则（公开 CLI，不碰数据库文件）。"""
    rule_json = tmp_path / f"rule-{argv0}.json"
    rule_json.write_text(
        json.dumps({
            "trigger": {"type": "shell_cmd", "argv0_any": [argv0], "arg_globs": ["*.lock"]},
            "remedy": {"kind": "backup"},
            "level": "silent",
            "source": "manual",
        }),
        encoding="utf-8",
    )
    proc = _tw_cli(["rule", "add", "--file", str(rule_json), "--status", "shadow"], home)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(not Path(twmod.DEFAULT_TW_PYTHON).is_file(), reason="本机未安装 Treppenwitz 环境")
def test_32_real_tw_full_loop_isolated_home(tmp_path, monkeypatch):
    """完整闭环（真实 tw 子进程 + 隔离 TW_HOME）：spark → 建 shadow 规则 → 列表 → 批准/拒绝
    → guard 触发备份 → undo 成功；并验证 Bridge 气泡文案。"""
    home = tmp_path / "twhome"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    (home / "config.json").write_text(
        json.dumps({"allowed_roots": [str(work)]}), encoding="utf-8"
    )
    monkeypatch.setenv("TW_HOME", str(home))
    monkeypatch.delenv("TREPPENWITZ_PYTHON", raising=False)
    monkeypatch.delenv("TREPPENWITZ_ROOT", raising=False)

    # 1) 灵感入池
    sparked = twmod.tw_spark("闭环灵感：--force 不是选项")
    assert sparked["ok"] is True and sparked["raw_id"] == 1 and sparked["source"] == "puppy"

    # 2) 两条 shadow 规则：#1 用来验证拒绝 + 短横线理由，#2 用来验证批准 → 备份 → 撤销
    _add_shadow_rule(home, tmp_path, "git")
    _add_shadow_rule(home, tmp_path, "npm")
    listed = twmod.tw_approve_list()
    assert listed["ok"] is True and [r["id"] for r in listed["rules"]] == [1, 2]
    assert all(r["status"] == "shadow" for r in listed["rules"])

    # 3) 拒绝 #1：理由以 -- 开头，作为单 token 传给 argparse，绝不会被当成新选项（rc 必须为 0）
    rejected = twmod.tw_approve_action(1, "reject", reason="--force")
    assert rejected["ok"] is True and rejected["returncode"] == 0
    assert rejected["action"] == "rejected" and rejected["rule_id"] == 1
    assert [r["id"] for r in twmod.tw_approve_list()["rules"]] == [2]

    # 4) Bridge 批准 #2（参数带空白）：以 tw 返回的 action 为准弹出「已批准规则 #2」
    from app.pet_shell.bridge import PetBridge

    bubbles: list[str] = []
    bridge = PetBridge(tmp_path / "ud", on_pet_bubble=bubbles.append)
    approved = bridge.tw_approve_action(2, " approve ", force=True)
    assert approved["ok"] is True and approved["action"] == "approved"
    assert approved["superseded_parent_id"] is None
    assert bubbles == ["已批准规则 #2"]
    assert twmod.tw_approve_list()["rules"] == []

    # 5) guard 真实触发备份（规则 #2 已 active），再经面板同一条通道撤销
    target = work / "package.lock"
    target.write_bytes(b"original-lock")
    guard = _tw_cli(
        ["guard", "shell", "--cwd", str(work), "--argv-json", json.dumps(["npm", "install", "package.lock"])],
        home,
    )
    assert guard.returncode == 0
    status = twmod.tw_status()
    assert status["ok"] is True and status["rules_by_status"] == {"rejected": 1, "active": 1}
    undoable = [ev for ev in status["recent_events"] if ev["undoable"]]
    assert len(undoable) == 1 and undoable[0]["kind"] == "fired" and undoable[0]["rule_id"] == 2
    backups = sorted((home / "backups").rglob("*package.lock"))  # <group>/<timestamp>_package.lock
    assert len(backups) == 1

    undone = bridge.tw_undo(undoable[0]["id"])
    assert undone["ok"] is True and undone["undone_event_id"] == undoable[0]["id"]
    assert undone["deleted_count"] == 1 and undone["missing_count"] == 0
    assert bubbles[-1] == "已撤销事件 #%d" % undoable[0]["id"]
    assert not backups[0].exists()  # 撤销删除的是备份副本，原文件不受影响
    assert target.read_bytes() == b"original-lock"
    assert all(not ev["undoable"] for ev in twmod.tw_status()["recent_events"])
    assert (home / "tw.db").is_file()  # 全程落在隔离目录，绝不触碰 ~/.tw


# ================================================================ Agent 路径：Runtime + 安全门


def test_40_agent_runtime_calls_with_safety_gate(tmp_path, monkeypatch):
    rt = AgentRuntime(REPO_ROOT / "puppy_agent" / "plugins", tmp_path / "agent_data")
    assert rt.load_plugin(PLUGIN_PATH)["ok"] is True
    live = _live_tw_module(monkeypatch, tmp_path)  # load_plugin 已把活模块换成本次执行的那份
    calls: list = []
    docs = {"status": {"ok": True, "schema_version": 1}, "approve": {"ok": True}}
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, docs))

    # 只读工具直接执行
    assert rt.call("tw_status")["ok"] is True
    assert rt.call("tw_approve_list")["ok"] is True
    assert calls == [["status", "--json"], ["approve", "--list-json"]]

    # 中风险写操作：必须先确认，确认前绝不碰子进程
    first = rt.call("tw_log", {"text": "卡住了"})
    assert first["ok"] is False and first["need_confirm"] is True and first["risk"] == "medium"
    assert len(calls) == 2
    confirmed = rt.call("tw_log", {"text": "卡住了"}, confirm_token=first["confirm_token"])
    assert confirmed["ok"] is True and calls[-1][:2] == ["log", "--source"]

    # 换了参数不能用旧令牌
    again = rt.call("tw_spark", {"text": "a"})
    assert rt.call("tw_spark", {"text": "b"}, confirm_token=again["confirm_token"])["ok"] is False
    assert len(calls) == 3

    # 高风险撤销同样要确认；参数类型错误在执行前被拦下
    assert rt.call("tw_undo", {"event_id": 1})["need_confirm"] is True
    bad = rt.call("tw_approve_action", {"rule_id": "abc", "action": "approve"})
    assert bad["ok"] is False and "参数不对" in bad["message"]
    assert len(calls) == 3


# ================================================================ 专项修复回归（P0 / P1 / P2）


def test_50_puppy_agent_boot_non_repo_cwd_loads_treppenwitz(tmp_path, monkeypatch):
    """P0-1：非 repo/ 工作目录下引导 puppy_agent_boot 不依赖 CWD，且可加载全部 6 个 tw 工具。"""
    import importlib.util

    monkeypatch.chdir(tmp_path)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    boot_file = REPO_ROOT / "legacy_v29" / "puppy_agent_boot.py"
    spec = importlib.util.spec_from_file_location("_test_puppy_agent_boot", str(boot_file))
    assert spec is not None and spec.loader is not None
    boot_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(boot_mod)

    pkg = boot_mod._pkg_dir()
    assert pkg.resolve() == (REPO_ROOT / "puppy_agent").resolve()
    info = boot_mod.boot()
    assert info["ok"] is True, info
    dirs = boot_mod.plugin_dirs()
    assert dirs and dirs[0].resolve() == (REPO_ROOT / "puppy_agent" / "plugins").resolve()

    rt = AgentRuntime(dirs[0], tmp_path / "agent_data")
    res = rt.load_plugin(dirs[0] / "treppenwitz.py")
    assert res["ok"] is True and res["plugin"] == "treppenwitz"
    assert {s.name for s in rt.registry.list()} == TOOL_NAMES


def test_51_gui_runtime_open_panel_treppenwitz_drawer_mode(tmp_path):
    """P0-2：_legacy_mode=True 时 open_panel('treppenwitz') 走副驾抽屉入口，托盘与抽屉标题同步覆盖。"""
    from app.pet_shell.runtime import GuiRuntime

    class _FakeWin:
        def __init__(self):
            self.shown = False
            self.restored = False
            self.js_calls: list[str] = []

        def show(self):
            self.shown = True

        def restore(self):
            self.restored = True

        def evaluate_js(self, code: str):
            self.js_calls.append(code)

    rt = GuiRuntime(tmp_path / "ud")
    win = _FakeWin()
    rt._panel_win = win
    rt._legacy_mode = True

    rt.open_panel("treppenwitz")
    assert win.shown is True and win.restored is True
    assert win.js_calls == ['window.__ppnOpenDrawer && window.__ppnOpenDrawer("treppenwitz")']

    drawer_js = (UI_DIR / "next_drawer.js").read_text(encoding="utf-8")
    assert "账本" in drawer_js and "pendingTab" in drawer_js
    runtime_src = (REPO_ROOT / "app" / "pet_shell" / "runtime.py").read_text(encoding="utf-8")
    assert 'open_panel("treppenwitz")' in runtime_src


def test_52_resolve_tw_env_precedence_config_sibling_and_src_pythonpath(tmp_path, monkeypatch):
    """P1-5：env > config.json > sibling/default 优先级，以及非 editable 解释器自动补 src PYTHONPATH。"""
    env_root = tmp_path / "env_tw"
    cfg_root = tmp_path / "cfg_tw"
    sib_root = tmp_path / "sib_tw"
    for d in (env_root, cfg_root, sib_root):
        d.mkdir()
    # 1) env 压过 config.json
    monkeypatch.setenv("TREPPENWITZ_PYTHON", sys.executable)
    monkeypatch.setenv("TREPPENWITZ_ROOT", str(env_root))
    loc = twmod.resolve_tw_env({"python": str(tmp_path / "other.exe"), "root": str(cfg_root)})
    assert loc["ok"] is True and loc["root"] == str(env_root) and loc["source"] == "env"

    # 2) 无 env 时走 config.json，且自动推断 <root>/.venv/Scripts/python.exe
    monkeypatch.delenv("TREPPENWITZ_PYTHON", raising=False)
    monkeypatch.delenv("TREPPENWITZ_ROOT", raising=False)
    fake_venv_py = cfg_root / ".venv" / "Scripts" / "python.exe"
    fake_venv_py.parent.mkdir(parents=True)
    fake_venv_py.write_bytes(b"")
    loc_cfg = twmod.resolve_tw_env({"root": str(cfg_root)})
    assert loc_cfg["ok"] is True and loc_cfg["python"] == str(fake_venv_py) and loc_cfg["source"] == "config"

    # 3) config.json timeout_s 生效
    rec = _Recorder(stdout='{"ok": true}')
    monkeypatch.setattr(twmod.subprocess, "run", rec)
    assert twmod.tw_status(cfg={"python": sys.executable, "root": str(cfg_root), "timeout_s": 2.5})["ok"] is True
    assert rec.calls[-1][1]["timeout"] == 2.5

    # 4) 无 env 且无 config 时走 sibling 探测
    sib_venv_py = sib_root / ".venv" / "Scripts" / "python.exe"
    sib_venv_py.parent.mkdir(parents=True)
    sib_venv_py.write_bytes(b"")
    monkeypatch.setattr(twmod, "_discover_sibling_root", lambda: str(sib_root))
    loc_sib = twmod.resolve_tw_env({})
    assert loc_sib["ok"] is True and loc_sib["root"] == str(sib_root) and loc_sib["source"] == "sibling"

    # 5) 均不可用时优雅降级并提示 config.json 与环境变量
    monkeypatch.setattr(twmod, "_discover_sibling_root", lambda: "")
    monkeypatch.setattr(twmod, "DEFAULT_TW_PYTHON", str(tmp_path / "missing" / "python.exe"))
    monkeypatch.setattr(twmod, "DEFAULT_TW_ROOT", str(tmp_path / "missing"))
    bad = twmod.resolve_tw_env({})
    assert bad["ok"] is False and "config.json" in bad["error"] and "TREPPENWITZ_PYTHON" in bad["error"]


def test_53_src_layout_pythonpath_fallback_real_subprocess_and_bridge_cfg(tmp_path, monkeypatch):
    """P1-5 实跑：包位于 <root>/src/tw（非 editable 解释器）且宿主 PYTHONPATH 被污染时仍可成功执行。"""
    from app.core.config import default_config, save_config
    from app.pet_shell.bridge import PetBridge

    src_root = tmp_path / "src_tw_root"
    pkg_dir = src_root / "src" / "tw"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        'import json, os, sys\n'
        'sys.stdout.write(json.dumps({"ok": True, "shadow_ready": 0, "pythonpath": os.environ.get("PYTHONPATH", "")}))\n',
        encoding="utf-8",
    )

    monkeypatch.delenv("TREPPENWITZ_PYTHON", raising=False)
    monkeypatch.delenv("TREPPENWITZ_ROOT", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "poisoned_host_site"))
    monkeypatch.setenv("TW_HOME", str(tmp_path / "isolated_twhome"))

    ud = tmp_path / "ud"
    cfg = default_config()
    cfg["treppenwitz"] = {"python": sys.executable, "root": str(src_root), "timeout_s": 5.0}
    save_config(ud / "config.json", cfg)

    bridge = PetBridge(ud)
    res = bridge.tw_status()
    assert res["ok"] is True
    assert res["pythonpath"] == str(src_root / "src")


def test_54_bridge_server_action_precedence_and_defensive_bubbles(tmp_path, monkeypatch):
    """P1-4 & P2-4：服务端 action 严格优先于入参；异常 shadow_ready 与无 ID undo 安全降级。"""
    from app.pet_shell.bridge import PetBridge

    live = _live_tw_module(monkeypatch, tmp_path)
    bubbles: list[str] = []
    bridge = PetBridge(tmp_path / "ud", on_pet_bubble=bubbles.append)
    calls: list = []

    # 服务端明确返回 rejected，即使入参写的是 " approve " 也必须弹「已拒绝」
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, {
        "approve": {"ok": True, "action": "rejected", "rule_id": 8},
    }))
    assert bridge.tw_approve_action(8, " approve ")["ok"] is True
    assert bubbles[-1] == "已拒绝规则 #8"

    # 服务端返回非数字 shadow_ready 时不抛异常
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, {
        "status": {"ok": True, "shadow_ready": "not-a-number"},
    }))
    assert bridge.tw_status()["ok"] is True

    # tw_undo(None) 且返回值缺少 undone_event_id 时绝不拼出 "#None"
    monkeypatch.setattr(live, "run_tw", _fake_run_tw(calls, {
        "undo": {"ok": True},
    }))
    assert bridge.tw_undo(None)["ok"] is True
    assert bubbles[-1] == "已撤销最近一次备份"
    assert "None" not in bubbles[-1]


def test_55_treppenwitz_tab_js_syntax_button_reset_and_local_time():
    """P1-1 / P1-2 / P1-3 / P2-1 / P2-2 / P2-3：静态守卫 + Node 语法与真实行为验证。"""
    js_path = UI_DIR / "treppenwitz_tab.js"
    drawer_path = UI_DIR / "next_drawer.js"
    panel_text = (UI_DIR / "panel.html").read_text(encoding="utf-8")
    js_text = js_path.read_text(encoding="utf-8")

    # 静态布局与安全守卫
    assert "textarea::placeholder" in panel_text
    assert 'overflow-x:auto' in panel_text
    assert "function restoreBtn(" in js_text
    assert "function formatLocalTime(" in js_text
    assert "function extractRuleLevel(" in js_text
    assert '1 1 280px' in js_text
    assert 'whiteSpace = "normal"' in js_text

    # Node.js 语法校验与最小模拟 DOM 行为测试
    node_probe = subprocess.run(["node", "--version"], capture_output=True, text=True, check=False)
    if node_probe.returncode != 0:
        pytest.skip("本机未安装 node，跳过 JS 运行时验证")

    for script_path in (js_path, drawer_path):
        chk = subprocess.run(["node", "--check", str(script_path)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, chk.stderr

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = '';
    this.textContent = '';
    this.title = '';
    this.style = {};
    this.dataset = {};
    this.children = [];
    this.listeners = {};
    this.disabled = false;
    this.isConnected = true;
    this.value = '';
  }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  replaceChildren(...cs) { this.children = []; cs.forEach(c => this.appendChild(c)); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel === 'button[data-rid]' && cur.tagName === 'BUTTON' && cur.dataset.rid !== undefined) return cur;
      if (sel === 'button[data-eid]' && cur.tagName === 'BUTTON' && cur.dataset.eid !== undefined) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
}

const byId = {};
[
  'tw-avail-badge', 'tw-ready-badge', 'tw-stats', 'tw-error',
  'tw-input', 'tw-input-feedback', 'btn-tw-log', 'btn-tw-spark',
  'btn-tw-refresh', 'tw-approve-count', 'tw-approve-list', 'tw-events-table',
].forEach(id => { byId[id] = new El('div'); });

const fakeApi = {
  async tw_status() {
    return {
      ok: true,
      shadow_ready: 0,
      shadow_total: 1,
      rules_by_status: { shadow: 1 },
      pending_new: 0,
      ferment: { raw_new: 0, seeds_fermenting: 0, seeds_compost: 0 },
      allowed_roots: ['C:\\Users\\<USER>', 'D:\\puppy'],
      config_warning: 'long warning text that must wrap cleanly',
      recent_events: [{ id: 42, ts: '2026-12-09T04:44:57+00:00', rule_id: 7, kind: 'fired', undoable: true }],
    };
  },
  async tw_approve_list() {
    return {
      ok: true,
      rules: [{
        id: 7,
        version: 1,
        parent_id: null,
        source: 'manual',
        human_summary: '── 規則 #7（來源：manual，版本 v1，模式：silent）──\n觸發：測試',
        shadow_stats: { ready: false, hits: 0, distinct_days: 0 },
      }],
    };
  },
  async tw_approve_action() { throw new Error('network boom'); },
  async tw_undo() { return { ok: false, error: 'undo failed' }; },
};

const ctx = {
  window: { pywebview: { api: fakeApi } },
  document: {
    readyState: 'complete',
    createElement: (tag) => new El(tag),
    getElementById: (id) => byId[id] || null,
    addEventListener: () => {},
  },
  setTimeout,
  clearTimeout,
  console,
  Date,
  Promise,
  Number,
  String,
  Boolean,
  Array,
  Object,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);

(async () => {
  await ctx.window.__ppnLoadTreppenwitzTab();

  // 1. 验证本地时区渲染（与 Node new Date 一致，且不是直接丢掉 +00:00 的 UTC 截断）
  const evRow = byId['tw-events-table'].children[0];
  const renderedTs = evRow.children[1].textContent;
  const d = new Date('2026-12-09T04:44:57+00:00');
  const pad = n => String(n).padStart(2, '0');
  const expectedTs = `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  if (renderedTs !== expectedTs) {
    throw new Error(`local time mismatch: got=${renderedTs} expected=${expectedTs}`);
  }

  // 2. 验证规则卡片展示模式标识（silent）与换行告警块（非 nowrap badge）
  const card = byId['tw-approve-list'].children[0];
  const titleRow = card.children[0].children[0];
  const titleTexts = titleRow.children.map(c => c.textContent).join(' ');
  if (!titleTexts.includes('silent')) {
    throw new Error(`missing mode badge in card title: ${titleTexts}`);
  }
  const warnNode = byId['tw-stats'].children.find(c => c.textContent.includes('配置告警'));
  if (!warnNode || warnNode.className.includes('badge') || warnNode.style.whiteSpace !== 'normal') {
    throw new Error('config_warning must render as wrapping block, not nowrap badge');
  }

  // 3. 验证撤销按钮二次点击后失败时，恢复 disabled=false 且文字复原为「撤销」
  const undoBtn = evRow.children[4].children[0];
  const evClick = byId['tw-events-table'].listeners.click[0];
  evClick({ target: undoBtn });
  if (undoBtn.textContent !== '确认撤销？') throw new Error('undo did not arm');
  evClick({ target: undoBtn });
  await new Promise(r => setTimeout(r, 30));
  if (undoBtn.disabled !== false || undoBtn.textContent !== '撤销') {
    throw new Error(`undo button did not reset: disabled=${undoBtn.disabled} text=${undoBtn.textContent}`);
  }

  // 4. 验证强制批准按钮 catch 失败后恢复为「强制批准…」
  const approveBtn = card.children[1].children[0];
  const appClick = byId['tw-approve-list'].listeners.click[0];
  appClick({ target: approveBtn });
  if (approveBtn.textContent !== '确认强制批准？') throw new Error('force approve did not arm');
  appClick({ target: approveBtn });
  await new Promise(r => setTimeout(r, 30));
  if (approveBtn.disabled !== false || approveBtn.textContent !== '强制批准…') {
    throw new Error(`approve button did not reset: disabled=${approveBtn.disabled} text=${approveBtn.textContent}`);
  }
  console.log('JS_BEHAVIOR_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
    run = subprocess.run(
        ["node", "-e", harness, str(js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert run.returncode == 0 and "JS_BEHAVIOR_OK" in run.stdout, run.stderr or run.stdout


def test_56_bridge_load_tw_module_disk_fallback_when_excluded_from_pyz(monkeypatch):
    """P1-7：模拟冻结态 PYZ 排除 puppy_agent.plugins 后，PetBridge 仍能从磁盘单源加载 treppenwitz.py。"""
    from app.pet_shell.bridge import PetBridge

    orig_mod = sys.modules.get("puppy_agent.plugins.treppenwitz")
    monkeypatch.delitem(sys.modules, "puppy_agent.plugins.treppenwitz", raising=False)

    real_import = importlib.import_module

    def _blocked_import(name, package=None):
        if name == "puppy_agent.plugins.treppenwitz":
            raise ModuleNotFoundError(name)
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _blocked_import)
    try:
        loaded = PetBridge._load_tw_module()
        assert Path(loaded.__file__).resolve() == PLUGIN_PATH.resolve()
        assert callable(getattr(loaded, "tw_status", None))
    finally:
        if orig_mod is not None:
            sys.modules["puppy_agent.plugins.treppenwitz"] = orig_mod
