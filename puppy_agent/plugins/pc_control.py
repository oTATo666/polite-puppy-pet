# -*- coding: utf-8 -*-
"""
插件：电脑控制（R6-A / SDK v2）
===============================

将 main.py 的 8 个系统工具桥接到 Agent 运行时，使聊天窗可通过
RulePlanner / ModelPlanner + SafetyGate 执行本机电脑操作。

硬约束：
  · import 时无任何副作用（不 import main、不 import 联网模块、不起线程、不碰外设）；
  · 所有权限以设置页（main.py::run_tool / _tool_cfg）为唯一权威；
  · 桥接对象通过 ctx.shared["pc_tools"] 在**调用时**读取；
  · 剪贴板正文只进 display（给界面卡片看），绝不进 summary / brief / hint。
"""

from __future__ import annotations

import re
from typing import Any

from ..core.plugin import Plugin, PluginManifest, RiskLevel, ToolSpec

# 默认等级（桥接未提供 level() 时兜底，与 main.py TOOL_SPECS 一致）
_DEFAULT_LEVELS: dict[str, int] = {
    "sys_info": 0,
    "screenshot": 1,
    "open_app": 1,
    "open_url": 1,
    "volume": 1,
    "open_path": 1,
    "clipboard_read": 2,
    "lock_screen": 2,
}

# 永远需要确认的工具（即使 confirm_level 设得更高也不自动放行）
FORCE_CONFIRM: set[str] = {
    "pc_clipboard_read",
    "pc_lock_screen",
    "pc_open_url",
    "pc_open_app",
    "pc_open_path",
}

_VALID_VOLUME_ACTIONS = ("up", "down", "mute")
_URL_RE = re.compile(r"^https?://[^\s\x00-\x1f\x7f]+$", re.I)
_CTRL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_FORBIDDEN_SCHEME_RE = re.compile(r"^(?:file|javascript|data|cmd|vbscript|about):", re.I)
_CLIPBOARD_DISPLAY_MAX = 800


def _validate_url_arg(url: str) -> str:
    """校验 pc_open_url 的 url 参数；合法返回空串，非法返回拒绝原因。"""
    u = str(url or "").strip()
    if not u:
        return "网址不能为空"
    if _CTRL_OR_SPACE_RE.search(u):
        return "网址不能包含空白或控制字符"
    if _FORBIDDEN_SCHEME_RE.match(u):
        return "禁止该协议链接，只允许 http:// 或 https://"
    if not _URL_RE.match(u):
        return "只接受 http:// 或 https:// 链接"
    rest = u.split("://", 1)[1]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not host:
        return "网址缺少主机名"
    return ""


def _validate_volume_arg(action: str) -> str:
    act = str(action or "").strip().lower()
    if act not in _VALID_VOLUME_ACTIONS:
        return "音量操作只能是 up / down / mute"
    return ""


def _extract_clipboard_text(res: dict[str, Any]) -> str:
    """从 run_tool / 桥接结果中提取剪贴板正文。"""
    if isinstance(res.get("clipboard_text"), str):
        return res["clipboard_text"]
    msg = str(res.get("message") or "")
    # 兼容直接返回 _tool_clipboard_read 字符串："剪贴板（N 字）：正文"
    m = re.match(r"^剪贴板（\d+\s*字）：(.*)$", msg, re.S)
    if m:
        return m.group(1)
    if "剪贴板是空的" in msg:
        return ""
    return msg


class PcControlPlugin(Plugin):
    manifest = PluginManifest(
        id="pc_control",
        name="电脑控制",
        version="1.0.0",
        description="受设置页权限与安全门约束的本机电脑操作（状态、截图、音量、网页、应用、路径、剪贴板、锁屏）",
        author="polite-puppy",
        permissions=["screen", "audio", "clipboard", "app_open", "system"],
    )

    def setup(self, ctx) -> None:
        self.ctx = ctx

    def _bridge(self) -> dict[str, Any] | None:
        ctx = getattr(self, "ctx", None)
        shared = getattr(ctx, "shared", None) if ctx is not None else None
        if isinstance(shared, dict):
            b = shared.get("pc_tools")
            if isinstance(b, dict):
                return b
        return None

    def _make_guard(self, tool_name: str, raw_name: str):
        def _guard(args: dict[str, Any]) -> str:
            a = args or {}
            # 先做本地参数安全底线校验（不依赖桥接也能拦住非法协议/枚举）
            if raw_name == "open_url":
                err = _validate_url_arg(str(a.get("url") or ""))
                if err:
                    return err
            elif raw_name == "volume":
                err = _validate_volume_arg(str(a.get("action") or ""))
                if err:
                    return err
            elif raw_name == "open_app":
                if not str(a.get("app") or "").strip():
                    return "缺少应用名称"
            elif raw_name == "open_path":
                if not str(a.get("path") or "").strip():
                    return "缺少路径参数"

            bridge = self._bridge()
            if not bridge:
                return "电脑控制桥接未就绪"
            precheck = bridge.get("precheck")
            if callable(precheck):
                reason = precheck(raw_name, a)
                if reason:
                    return str(reason)
            return ""

        return _guard

    def _make_risk_fn(self, tool_name: str, raw_name: str):
        def _risk(_args: dict[str, Any]) -> RiskLevel:
            bridge = self._bridge() or {}
            level_fn = bridge.get("level")
            try:
                level = int(level_fn(raw_name)) if callable(level_fn) else _DEFAULT_LEVELS.get(raw_name, 1)
            except Exception:
                level = _DEFAULT_LEVELS.get(raw_name, 1)
            if level == 0:
                return RiskLevel.LOW
            if tool_name in FORCE_CONFIRM:
                return RiskLevel.MEDIUM
            confirm_fn = bridge.get("confirm_level")
            try:
                confirm_level = int(confirm_fn()) if callable(confirm_fn) else 2
            except Exception:
                confirm_level = 2
            if level >= confirm_level:
                return RiskLevel.MEDIUM
            return RiskLevel.LOW

        return _risk

    def _make_invoke(self, tool_name: str, raw_name: str):
        def _invoke(args: dict[str, Any]) -> dict[str, Any]:
            bridge = self._bridge()
            if not bridge or not callable(bridge.get("run")):
                return {"ok": False, "summary": "电脑控制桥接未就绪",
                        "message": "电脑控制桥接未就绪"}
            res = bridge["run"](raw_name, dict(args or {}))
            if not isinstance(res, dict):
                return {"ok": False, "summary": "工具返回格式不对",
                        "message": "工具返回格式不对"}
            if not res.get("ok"):
                msg = str(res.get("message") or "执行失败")
                return {"ok": False, "summary": msg, "brief": msg, "message": msg}

            msg = str(res.get("message") or "已执行")

            if raw_name == "sys_info":
                return {"ok": True, "summary": msg, "brief": msg,
                        "display": msg, "message": msg}

            if raw_name == "screenshot":
                fname = str(res.get("filename") or "")
                if not fname:
                    m = re.search(r"([^\s：:/\\]+\.png)", msg, re.I)
                    fname = m.group(1) if m else msg
                summary = "已截图保存：%s" % fname
                full_path = str(res.get("path") or fname)
                return {"ok": True, "summary": summary, "brief": summary,
                        "display": full_path, "message": summary}

            if raw_name == "clipboard_read":
                raw_text = _extract_clipboard_text(res)
                if not raw_text:
                    summary = "剪贴板是空的"
                    return {"ok": True, "summary": summary, "brief": summary,
                            "display": "", "untrusted": True, "message": summary}
                n = len(raw_text)
                summary = "已读取剪贴板（%d 字）" % n
                if n > _CLIPBOARD_DISPLAY_MAX:
                    disp = raw_text[:_CLIPBOARD_DISPLAY_MAX] + "\n…（共 %d 字，已截断至前 %d 字）" % (
                        n, _CLIPBOARD_DISPLAY_MAX)
                else:
                    disp = raw_text
                return {"ok": True, "summary": summary, "brief": summary,
                        "display": disp, "untrusted": True, "message": summary}

            return {"ok": True, "summary": msg, "brief": msg, "message": msg}

        return _invoke

    def tools(self) -> list:
        return [
            ToolSpec(
                name="pc_sys_info",
                description="查看本机电脑状态（内存、磁盘空间、显卡占用，只读不改）",
                risk=RiskLevel.LOW,
                parameters={"type": "object", "properties": {}},
                invoke=self._make_invoke("pc_sys_info", "sys_info"),
                guard=self._make_guard("pc_sys_info", "sys_info"),
                risk_fn=self._make_risk_fn("pc_sys_info", "sys_info"),
                permissions=["system"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "只读"],
                examples=[{}],
            ),
            ToolSpec(
                name="pc_screenshot",
                description="截取当前电脑屏幕并保存到本地截图目录（不上传任何地方）",
                risk=RiskLevel.LOW,
                parameters={"type": "object", "properties": {}},
                invoke=self._make_invoke("pc_screenshot", "screenshot"),
                guard=self._make_guard("pc_screenshot", "screenshot"),
                risk_fn=self._make_risk_fn("pc_screenshot", "screenshot"),
                permissions=["screen"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "pc_action"],
                examples=[{}],
            ),
            ToolSpec(
                name="pc_open_app",
                description="打开设置页白名单里的本机应用（如记事本、计算器、画图、资源管理器、浏览器）",
                risk=RiskLevel.MEDIUM,
                parameters={
                    "type": "object",
                    "properties": {
                        "app": {"type": "string",
                                "description": "白名单应用名或 exe 名"},
                    },
                    "required": ["app"],
                },
                invoke=self._make_invoke("pc_open_app", "open_app"),
                guard=self._make_guard("pc_open_app", "open_app"),
                risk_fn=self._make_risk_fn("pc_open_app", "open_app"),
                permissions=["app_open"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "pc_action"],
                examples=[{"app": "notepad.exe"}, {"app": "calc.exe"}],
            ),
            ToolSpec(
                name="pc_open_url",
                description="用默认浏览器打开 http 或 https 网页链接",
                risk=RiskLevel.MEDIUM,
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string",
                                "description": "http:// 或 https:// 链接"},
                    },
                    "required": ["url"],
                },
                invoke=self._make_invoke("pc_open_url", "open_url"),
                guard=self._make_guard("pc_open_url", "open_url"),
                risk_fn=self._make_risk_fn("pc_open_url", "open_url"),
                permissions=["app_open"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "pc_action"],
                examples=[{"url": "https://example.com"}],
            ),
            ToolSpec(
                name="pc_volume",
                description="调节电脑系统音量（调大 up / 调小 down / 静音 mute）",
                risk=RiskLevel.LOW,
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["up", "down", "mute"],
                            "description": "音量动作：up / down / mute",
                        },
                    },
                    "required": ["action"],
                },
                invoke=self._make_invoke("pc_volume", "volume"),
                guard=self._make_guard("pc_volume", "volume"),
                risk_fn=self._make_risk_fn("pc_volume", "volume"),
                permissions=["audio"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "pc_action"],
                examples=[{"action": "down"}, {"action": "mute"}],
            ),
            ToolSpec(
                name="pc_open_path",
                description="打开用户目录下的本地文件或文件夹（仅限用户目录）",
                risk=RiskLevel.MEDIUM,
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string",
                                 "description": "用户目录下的路径"},
                    },
                    "required": ["path"],
                },
                invoke=self._make_invoke("pc_open_path", "open_path"),
                guard=self._make_guard("pc_open_path", "open_path"),
                risk_fn=self._make_risk_fn("pc_open_path", "open_path"),
                permissions=["app_open"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "pc_action"],
                examples=[{"path": "~/Desktop"}],
            ),
            ToolSpec(
                name="pc_clipboard_read",
                description="读取本机剪贴板里的文本（仅显示在界面卡片中，不进入模型提示词）",
                risk=RiskLevel.MEDIUM,
                parameters={"type": "object", "properties": {}},
                invoke=self._make_invoke("pc_clipboard_read", "clipboard_read"),
                guard=self._make_guard("pc_clipboard_read", "clipboard_read"),
                risk_fn=self._make_risk_fn("pc_clipboard_read", "clipboard_read"),
                permissions=["clipboard"],
                data_class="secret",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "只读"],
                examples=[{}],
            ),
            ToolSpec(
                name="pc_lock_screen",
                description="立即锁定当前电脑屏幕",
                risk=RiskLevel.MEDIUM,
                parameters={"type": "object", "properties": {}},
                invoke=self._make_invoke("pc_lock_screen", "lock_screen"),
                guard=self._make_guard("pc_lock_screen", "lock_screen"),
                risk_fn=self._make_risk_fn("pc_lock_screen", "lock_screen"),
                permissions=["system"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["pc", "pc_action"],
                examples=[{}],
            ),
        ]
