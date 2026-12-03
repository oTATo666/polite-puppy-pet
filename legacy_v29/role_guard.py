# -*- coding: utf-8 -*-
"""礼貌小狗 v2.7 · 角色能力令牌与污点守卫（顶层模块，不改 safety.py）
================================================================

职责（对应 v2.7 修订方案 §6 & 任务 C）：
  1. 解析 `role_profiles.json`，按角色（academy / miko / slugger）签发单次请求的
     最小能力令牌（CapabilityToken）；
  2. 高危工具（HIGH：fs_delete / mem_forget / msg_send / app_open）默认不可见，
     除非显式传 `explicit_high_tools` 且经过用户确认；
  3. 急停熔断（pc_killswitch）或持久约束（只读不改 / 严禁外发）在签发令牌时直接裁剪；
  4. 污点守卫（tainted=True，来自文件/网页/剪贴板/OCR 的内容）：严禁触发任何 `pc_*` 动作；
  5. 向 `puppy_agent/core/executor.py` 只传抽象集合 `allowed_tools: set[str]`，
     保证 `puppy_agent/` 目录下零皮肤隔离违禁词。
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HIGH_RISK_TOOLS = frozenset({"fs_delete", "mem_forget", "msg_send", "app_open"})
WRITE_OR_MUTATE_TOOLS = frozenset({
    "fs_write", "fs_delete", "mem_forget", "msg_send", "app_open",
    "note_add", "remind_set", "remind_cancel", "tri_mem_record",
    "pc_volume", "pc_open_app", "pc_open_url", "pc_open_path", "pc_lock_screen",
})
NET_TOOLS = frozenset({"msg_send", "pc_open_url"})

_READONLY_FLAGS = ("只读不改", "只起草不发送", "只看不改", "readonly")
_NO_NET_FLAGS = ("严禁外发", "禁止外发", "禁止联网", "不外发")


def load_role_profiles(path: Path | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else (Path(__file__).resolve().parent / "role_profiles.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


@dataclass
class CapabilityToken:
    token_id: str
    role_id: str
    allowed_tools: frozenset[str]
    write_scope: tuple[str, ...] = ()
    tainted_source: bool = False
    issued_at: float = field(default_factory=time.time)
    reason: str = ""

    def check(self, tool_name: str, *, tainted: bool = False) -> tuple[bool, str]:
        t = str(tool_name or "").strip()
        if not t:
            return False, "工具名为空"
        if (self.tainted_source or tainted) and t.startswith("pc_"):
            return False, f"污点内容禁止触发电脑控制动作：{t}"
        if t not in self.allowed_tools:
            return False, f"角色 {self.role_id} 无权调用工具 {t}（能力令牌未授权）"
        return True, ""


def issue_capability_token(
    role_id: str,
    *,
    profiles: dict[str, Any] | None = None,
    pc_killswitch: bool = False,
    persistent_constraints: list[str] | None = None,
    tainted_source: bool = False,
    explicit_high_tools: set[str] | None = None,
    reason: str = "",
) -> CapabilityToken:
    """为单次请求签发最小权限能力令牌。"""
    profs = profiles if isinstance(profiles, dict) else load_role_profiles()
    rid = str(role_id or "slugger").strip().lower()
    prof = profs.get(rid) if isinstance(profs.get(rid), dict) else {}

    allowed = set(str(x).strip() for x in (prof.get("allowed_tools") or []) if str(x).strip())
    # 高危工具默认不可见
    if not bool(prof.get("high_risk_visible", False)):
        allowed -= HIGH_RISK_TOOLS
    if explicit_high_tools:
        # 仅允许显式授权的已知高危工具（仍需走 safety.py 确认门）
        allowed |= {str(x).strip() for x in explicit_high_tools if str(x).strip()}

    # 急停熔断：直接剥离所有 pc_* 工具
    if pc_killswitch:
        allowed = {t for t in allowed if not t.startswith("pc_")}

    # 持久约束裁剪
    c_list = [str(c or "").strip().lower() for c in (persistent_constraints or []) if str(c or "").strip()]
    if any(k in c for c in c_list for k in _READONLY_FLAGS):
        allowed -= WRITE_OR_MUTATE_TOOLS
    if any(k in c for c in c_list for k in _NO_NET_FLAGS):
        allowed -= NET_TOOLS

    # 污点源直接剥离 pc_*
    if tainted_source:
        allowed = {t for t in allowed if not t.startswith("pc_")}

    write_scope = tuple(str(x) for x in (prof.get("write_scope") or []) if str(x).strip())
    return CapabilityToken(
        token_id=secrets.token_hex(8),
        role_id=rid,
        allowed_tools=frozenset(allowed),
        write_scope=write_scope,
        tainted_source=bool(tainted_source),
        reason=str(reason or "")[:120],
    )


def get_role_profile(role_id: str, profiles: dict[str, Any] | None = None) -> dict[str, Any]:
    profs = profiles if isinstance(profiles, dict) else load_role_profiles()
    rid = str(role_id or "slugger").strip().lower()
    p = profs.get(rid)
    return dict(p) if isinstance(p, dict) else {}


def mark_external_result_tainted(result: dict[str, Any]) -> dict[str, Any]:
    """T6 污点标记：任何外部 MCP/HTTP 返回进入模型前一律标 tainted=True & untrusted=True。"""
    out = dict(result or {})
    out["untrusted"] = True
    out["tainted"] = True
    return out


def check_skill_for_role(
    role_id: str,
    skill: dict[str, Any],
    *,
    profiles: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """校验角色是否有权调用指定外部/声明式技能（妙然 cloud_allowed=False 严禁联网技能）。"""
    profs = profiles if isinstance(profiles, dict) else load_role_profiles()
    rid = str(role_id or "slugger").strip().lower()
    prof = profs.get(rid) if isinstance(profs.get(rid), dict) else {}
    cloud_allowed = bool(prof.get("cloud_allowed", rid != "slugger"))
    is_net = bool(skill.get("network", str(skill.get("type") or "").lower() in ("http", "mcp")))
    if is_net and not cloud_allowed:
        return False, f"角色 {rid}（cloud_allowed=false）禁止调用联网技能「{skill.get('name') or skill.get('id')}」"
    allowed_skills = prof.get("allowed_skills")
    sid = str(skill.get("id") or "").strip()
    if isinstance(allowed_skills, list) and allowed_skills and sid and sid not in allowed_skills:
        allowed_roles = [str(x).strip().lower() for x in (skill.get("allowed_roles") or []) if str(x).strip()]
        if rid not in allowed_roles:
            return False, f"角色 {rid} 未授权技能 {sid}"
    return True, ""


# ------------------------------------------------------------------
# §4.4 调用前规则预路由（不调用模型）+ §6.2 审计日志落盘
# ------------------------------------------------------------------
_LOCAL_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/Users/|/home/|/working_dir/|\\\w+\\)")
_DIFFICULTY_WORDS = ("详细", "长文", "深度分析", "架构", "方案", "重构", "多步", "对比报告", "ppt", "演示文稿")
_ACADEMY_WORDS = ("总结", "文档", "文章", "写一份", "大纲", "ppt", "阅读", "翻译", "看图", "截图理解")
_MIKO_WORDS = ("报错", "崩溃", "异常", "日志", "排查", "安全", "审计", "权限", "为什么失败", "debug", "风控")
_SLUGGER_WORDS = ("音量", "静音", "截屏", "打开", "提醒", "清理内存", "体检", "记一下", "几点")


def pre_route(
    user_text: str,
    *,
    has_files: bool = False,
    has_images: bool = False,
    active_role: str | None = None,
    contains_personal_memory: bool = False,
    allow_cloud_with_redact: bool = False,
    length_threshold: int = 180,
) -> dict[str, Any]:
    """§4.4 确定性调用前预路由：选角色 + 候选档位 + 隐私与难度决策，不调用模型。"""
    text = str(user_text or "").strip()
    low = text.lower()
    reasons: list[str] = []

    # 1. 意图选角色
    role = active_role if active_role in ("academy", "miko", "slugger") else "slugger"
    if has_files or has_images or any(w in low for w in _ACADEMY_WORDS):
        role = "academy"
        reasons.append("intent:academy")
    elif any(w in low for w in _MIKO_WORDS):
        role = "miko"
        reasons.append("intent:miko")
    elif any(w in low for w in _SLUGGER_WORDS):
        role = "slugger"
        reasons.append("intent:slugger")
    else:
        reasons.append(f"intent:default({role})")

    # 2. 难度规则决定是否升 T2
    hard = bool(has_files or has_images or len(text) >= int(length_threshold) or any(w in low for w in _DIFFICULTY_WORDS))
    tier = "T2" if (role == "academy" or (role == "miko" and hard)) else ("T1" if len(text) > 8 else "T0")
    if role == "slugger":
        tier = "T0" if any(w in low for w in ("几点", "你好", "早安", "晚安", "拜拜")) else "T1"
    if hard and role != "slugger":
        reasons.append("difficulty:escalate_T2")

    # 3. 隐私规则：含本机路径或个人记忆片段 → 强制只允许 T1（除非用户显式开启脱敏上云）
    has_local_path = bool(_LOCAL_PATH_RE.search(text))
    privacy_locked_local = False
    if has_local_path or contains_personal_memory:
        if not allow_cloud_with_redact:
            if tier == "T2":
                tier = "T1"
            privacy_locked_local = True
            reasons.append("privacy:force_local_T1")
        else:
            reasons.append("privacy:redact_before_cloud")

    profiles = load_role_profiles()
    prof = profiles.get(role, {})
    return {
        "role": role,
        "tier": tier,
        "cloud_allowed": (tier == "T2") and (not privacy_locked_local) and bool(prof.get("cloud_allowed", role != "slugger")),
        "privacy_locked_local": privacy_locked_local,
        "needs_redact": bool((has_local_path or contains_personal_memory) and allow_cloud_with_redact),
        "candidate_tools": list(prof.get("allowed_tools", [])),
        "reasons": reasons,
    }


def append_audit_record(
    audit_path: Path,
    *,
    role_id: str,
    reason: str,
    token_id: str,
    tool_name: str,
    allowed: bool,
    confirmed: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """§6.2.7 审计落盘：记录谁（角色）、为什么（意图规则）、用了什么令牌、是否弹窗确认。"""
    rec = {
        "ts": round(time.time(), 3),
        "role": str(role_id),
        "reason": str(reason)[:160],
        "token_id": str(token_id),
        "tool": str(tool_name),
        "allowed": bool(allowed),
        "confirmed": bool(confirmed),
    }
    if extra:
        rec["extra"] = dict(extra)
    p = Path(audit_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec
