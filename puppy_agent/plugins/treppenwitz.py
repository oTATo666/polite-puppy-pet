# -*- coding: utf-8 -*-
"""
插件：Treppenwitz 外挂（P4-B）
============================

把本机 Treppenwitz「台阶账本」接进礼貌小狗：状态、倾诉/灵感、温室待审、
一键批准/拒绝、撤销。全部通过**子进程调用 Treppenwitz 环境的 Python**
（``python -m tw ...``）完成，解析 P4-A 的结构化 JSON 输出。

红线（P4-B 任务书）：
  1. 绝不直写 ``~/.tw/tw.db``——只走 ``tw`` CLI；
  2. 子进程一律 list argv + ``shell=False`` + ``CREATE_NO_WINDOW`` + ``timeout``，
     超时/报错走 Fail-Open：记日志、回传结构化错误，绝不抛未捕获异常；
  3. 隐私边界：``tw_log`` / ``tw_spark`` 只接收用户主动输入的摘要，
     禁止把聊天正文、邮件正文自动透传给账本。

解释器与工作目录：优先环境变量 ``TREPPENWITZ_PYTHON`` / ``TREPPENWITZ_ROOT``，
默认回退到 ``D:\\puppy\\Treppenwitz\\.venv\\Scripts\\python.exe`` 与
``D:\\puppy\\Treppenwitz``；找不到就优雅返回 ``available=False``。

本模块的辅助函数（``run_tw`` / ``tw_status`` / …）同时供 ``app.pet_shell.bridge.PetBridge``
复用，保证面板与 Agent 工具走同一条子进程通道。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

from ..core.plugin import Plugin, PluginManifest, RiskLevel, ToolSpec

PLUGIN_ID = "treppenwitz"
DEFAULT_TW_PYTHON = r"D:\puppy\Treppenwitz\.venv\Scripts\python.exe"
DEFAULT_TW_ROOT = r"D:\puppy\Treppenwitz"
TW_TIMEOUT_S = 5.0
TW_SOURCE_PUPPY = "puppy"
TW_MAX_TEXT_LEN = 2000
# 宿主进程的 Python 环境变量绝不能污染 Treppenwitz 自己的 .venv 解释器
_TW_ENV_STRIP = ("PYTHONHOME", "PYTHONPATH")
TW_MAX_REASON_LEN = 200

_log = logging.getLogger("ppn.tw")


# ------------------------------------------------------------------ 子进程通道


def resolve_tw_env() -> dict:
    """定位 Treppenwitz 的 Python 解释器与工作目录；不存在时返回 ``ok=False``（绝不抛异常）。"""
    python = (os.environ.get("TREPPENWITZ_PYTHON") or "").strip() or DEFAULT_TW_PYTHON
    root = (os.environ.get("TREPPENWITZ_ROOT") or "").strip() or DEFAULT_TW_ROOT
    try:
        python_ok = Path(python).is_file()
        root_ok = Path(root).is_dir()
    except (OSError, ValueError):
        python_ok = root_ok = False
    if not python_ok:
        return {"ok": False, "python": python, "root": root,
                "error": "Treppenwitz Python 解释器不存在：%s（可用 TREPPENWITZ_PYTHON 指定）" % python}
    if not root_ok:
        return {"ok": False, "python": python, "root": root,
                "error": "Treppenwitz 工作目录不存在：%s（可用 TREPPENWITZ_ROOT 指定）" % root}
    return {"ok": True, "python": python, "root": root, "error": ""}


def run_tw(args, *, timeout_s: float = TW_TIMEOUT_S, env=None) -> dict:
    """执行 ``python -m tw <args>`` 并解析其单段 JSON 输出（Fail-Open，绝不抛异常）。

    返回统一结构：``{"ok", "available", "returncode", ...tw 文档字段}``；
    ``ok=False`` 时附带 ``error``（超时 / 无法启动 / 非 JSON / tw 报错）。
    日志里只记子命令名（``args[0]``），绝不记录倾诉/灵感正文。
    """
    argv = [str(a) for a in (args or [])]
    if not argv:
        return {"ok": False, "available": False, "error": "tw 子命令不能为空"}
    located = resolve_tw_env()
    if not located.get("ok"):
        _log.warning("tw %s 不可用：%s", argv[0], located.get("error"))
        return {"ok": False, "available": False, "error": located.get("error", "Treppenwitz 不可用")}
    cmd = [located["python"], "-m", "tw", *argv]
    if env is None:
        # 复制宿主环境并剥离 PYTHONHOME / PYTHONPATH（保留 TW_HOME），防止小狗宿主的
        # Python 环境变量污染 Treppenwitz\.venv 解释器
        env = {k: v for k, v in os.environ.items() if k.upper() not in _TW_ENV_STRIP}
    try:
        proc = subprocess.run(
            cmd,
            cwd=located["root"],
            input="",
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=env,
        )
    except subprocess.TimeoutExpired:
        _log.warning("tw %s 超时（%.1fs）", argv[0], timeout_s)
        return {"ok": False, "available": True, "returncode": None,
                "error": "tw %s 超时（%.1fs）" % (argv[0], timeout_s), "timeout_s": timeout_s}
    except OSError as exc:
        _log.warning("tw %s 无法启动：%s", argv[0], exc)
        return {"ok": False, "available": False, "returncode": None,
                "error": "tw %s 无法启动：%s" % (argv[0], exc)}
    return _parse_tw_output(argv[0], proc.returncode, proc.stdout, proc.stderr)


def _parse_tw_output(sub: str, returncode: int, stdout: str | None, stderr: str | None) -> dict:
    """把 tw 的 stdout **整体**严格解析成一个 JSON 文档；解析失败回传结构化错误而不是抛异常。

    绝不把原始 stdout / stderr 片段塞进返回值（可能含未脱敏的 traceback 或用户路径），
    只在受控本机日志里记录最小诊断信息（子命令、退出码、输出长度），不记正文。
    """
    text = (stdout or "").strip()
    doc = None
    if text:
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
    if doc is None:
        _log.warning(
            "tw %s 输出不是合法 JSON（rc=%s, stdout=%d 字符, stderr=%d 字符）",
            sub, returncode, len(stdout or ""), len(stderr or ""),
        )
        return {"ok": False, "available": True, "returncode": returncode,
                "error": "tw %s 输出不是合法 JSON" % sub}
    if isinstance(doc, dict):
        res = {**doc, "ok": returncode == 0 and doc.get("ok") is not False}
    else:
        res = {"ok": returncode == 0, "result": doc}
    res["available"] = True
    res["returncode"] = returncode
    if returncode != 0 and (stderr or "").strip():
        _log.warning("tw %s 退出码 %s，stderr %d 字符（不透传到 UI / Agent）",
                     sub, returncode, len(stderr.strip()))
    return res


# ------------------------------------------------------------------ 能力辅助（Bridge / 工具共用）


def _clean_text(text, *, single_line: bool = True) -> str:
    """去首尾空白；``single_line`` 时把所有空白压成单空格（倾诉是一句话摘要），灵感保留换行。"""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return " ".join(raw.split()) if single_line else raw


def tw_status() -> dict:
    """``tw status --json``：规则/待审/温室/近期事件摘要。"""
    return run_tw(["status", "--json"])


def tw_log(text) -> dict:
    """``tw log --source puppy --json``：把一句挫败/摩擦写进待处理队列（用户主动输入）。"""
    msg = _clean_text(text)
    if not msg:
        return {"ok": False, "available": True, "error": "倾诉内容不能为空"}
    if len(msg) > TW_MAX_TEXT_LEN:
        return {"ok": False, "available": True,
                "error": "倾诉内容过长（≤%d 字）" % TW_MAX_TEXT_LEN}
    # ``--`` 之后的正文一律按位置参数处理，正文以 ``-`` 开头也不会被当成选项
    return run_tw(["log", "--source", TW_SOURCE_PUPPY, "--json", "--", msg])


def tw_spark(text) -> dict:
    """``tw spark --source puppy --json``：把半成品灵感丢进发酵池（用户主动输入）。"""
    msg = _clean_text(text, single_line=False)
    if not msg:
        return {"ok": False, "available": True, "error": "灵感内容不能为空"}
    if len(msg) > TW_MAX_TEXT_LEN:
        return {"ok": False, "available": True,
                "error": "灵感内容过长（≤%d 字）" % TW_MAX_TEXT_LEN}
    return run_tw(["spark", "--source", TW_SOURCE_PUPPY, "--json", "--", msg])


def tw_approve_list() -> dict:
    """``tw approve --list-json``：只读列出全部 shadow 规则，统一放在 ``rules`` 键下。"""
    res = run_tw(["approve", "--list-json"])
    rules = res.pop("result", None)
    res["rules"] = rules if isinstance(rules, list) else []
    return res


def _positive_id(value) -> int | None:
    """把 rule_id / event_id 收敛为正整数；``bool`` 与非正数一律拒绝（返回 ``None``）。"""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def tw_approve_action(rule_id, action: str, *, force: bool = False, reason=None) -> dict:
    """非交互批准 / 拒绝一条 shadow 规则（不读 stdin）。参数不合法时绝不拉起子进程。"""
    rid = _positive_id(rule_id)
    if rid is None:
        return {"ok": False, "available": True, "error": "rule_id 必须是正整数"}
    act = str(action or "").strip().lower()
    if act == "approve":
        argv = ["approve", str(rid), "--yes", "--json"]
        if force:
            argv.append("--force")
    elif act == "reject":
        argv = ["approve", str(rid), "--reject", "--json"]
        clean_reason = _clean_text(reason)[:TW_MAX_REASON_LEN]
        # 单 token ``--reason=<text>``：即使正文以 ``-`` 开头也不会被 argparse 当成新选项；纯空白忽略
        if clean_reason:
            argv.append(f"--reason={clean_reason}")
    else:
        return {"ok": False, "available": True, "error": "action 只能是 approve / reject"}
    return run_tw(argv)


def tw_undo(event_id=None) -> dict:
    """``tw undo [event_id] --json``：撤销一条可撤销的 fired 备份事件。"""
    argv = ["undo"]
    if event_id is not None:
        eid = _positive_id(event_id)
        if eid is None:
            return {"ok": False, "available": True, "error": "event_id 必须是正整数"}
        argv.append(str(eid))
    argv.append("--json")
    return run_tw(argv)


# ------------------------------------------------------------------ 插件


class TreppenwitzPlugin(Plugin):
    manifest = PluginManifest(
        id=PLUGIN_ID,
        name="Treppenwitz 外挂",
        version="1.0.0",
        description=("经本机 tw CLI 读写 Treppenwitz 台阶账本：状态、倾诉/灵感、"
                     "温室待审、批准/拒绝、撤销（绝不直写账本数据库文件）"),
        min_core_version="1.1.0",
    )

    def setup(self, ctx) -> None:
        self.ctx = ctx

    def tools(self) -> list:
        _id = {"type": "object", "properties": {}}
        return [
            ToolSpec(
                name="tw_status",
                description="读取 Treppenwitz 状态摘要：各状态规则数、待审 shadow 数、温室发酵/堆肥数、近期事件（只读，本机子进程）",
                risk=RiskLevel.LOW,
                parameters=_id,
                invoke=lambda _a: tw_status(),
                tags=["Treppenwitz", "只读"],
                data_class="local_only",
                idempotent=True,
                timeout_s=6,
            ),
            ToolSpec(
                name="tw_approve_list",
                description="只读列出 Treppenwitz 全部待审（shadow）规则：白话摘要、版本差异、影子统计",
                risk=RiskLevel.LOW,
                parameters=_id,
                invoke=lambda _a: tw_approve_list(),
                tags=["Treppenwitz", "只读"],
                data_class="local_only",
                idempotent=True,
                timeout_s=6,
            ),
            ToolSpec(
                name="tw_log",
                description=("把一句挫败/摩擦记录进 Treppenwitz 待处理队列（source=puppy）。"
                             "只能传用户主动说出的摘要，禁止把聊天正文、邮件正文整段透传"),
                risk=RiskLevel.MEDIUM,
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "一句话挫败摘要（≤2000 字）"}},
                    "required": ["text"],
                },
                invoke=lambda a: tw_log(a.get("text")),
                tags=["Treppenwitz", "倾诉"],
                data_class="local_only",
                timeout_s=6,
            ),
            ToolSpec(
                name="tw_spark",
                description=("把半成品想法/灵感丢进 Treppenwitz 发酵池（source=puppy）。"
                             "只能传用户主动说出的摘要，禁止把聊天正文、邮件正文整段透传"),
                risk=RiskLevel.MEDIUM,
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "一句灵感（≤2000 字）"}},
                    "required": ["text"],
                },
                invoke=lambda a: tw_spark(a.get("text")),
                tags=["Treppenwitz", "灵感"],
                data_class="local_only",
                timeout_s=6,
            ),
            ToolSpec(
                name="tw_approve_action",
                description=("批准或拒绝一条 shadow 规则：action=approve（可 force 越过影子门槛）/ reject（可附 reason，自动脱敏）"),
                risk=RiskLevel.MEDIUM,
                parameters={
                    "type": "object",
                    "properties": {
                        "rule_id": {"type": "integer", "description": "shadow 规则 ID"},
                        "action": {"type": "string", "description": "approve / reject"},
                        "force": {"type": "boolean", "description": "未达影子门槛时仍批准（默认 false）"},
                        "reason": {"type": "string", "description": "拒绝理由（可选，自动脱敏）"},
                    },
                    "required": ["rule_id", "action"],
                },
                invoke=lambda a: tw_approve_action(
                    a.get("rule_id"), a.get("action"), force=bool(a.get("force")), reason=a.get("reason")
                ),
                tags=["Treppenwitz", "审批"],
                data_class="local_only",
                timeout_s=6,
            ),
            ToolSpec(
                name="tw_undo",
                description="撤销一条可撤销的 fired 备份事件：删除它创建的备份副本（不可逆）",
                risk=RiskLevel.HIGH,
                destructive=True,
                parameters={
                    "type": "object",
                    "properties": {"event_id": {"type": "integer", "description": "要撤销的事件 ID"}},
                    "required": ["event_id"],
                },
                invoke=lambda a: tw_undo(a.get("event_id")),
                tags=["Treppenwitz", "撤销"],
                data_class="local_only",
                timeout_s=6,
            ),
        ]
