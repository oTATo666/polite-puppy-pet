# -*- coding: utf-8 -*-
"""礼貌小狗 v2.5 · 三态千逐分工协作引擎（Super Mode · Bounded Triform Council）
============================================================================

让「时迁 / 玖曦 / 妙然」三位千逐同屏出现、按职责分工商讨并给出唯一可执行结论，
同时用硬性工程护栏杜绝“过度聊天 / 互相寒暄 / 无限拉扯”：

  1. 严格分工：
     - 时迁（academy · 统筹拆解）：定目标、拆步骤、划主线；
     - 玖曦（miko · 风控核验）：冷峻少言，只查风险、权限、急停与持久约束；
     - 妙然（slugger · 执行落地）：给动作、工具建议与验收标准。
  2. 防过度聊天硬红线：
     - MAX_ROUNDS = 1（固定 1 轮：拆解 → 风控 → 落地 → 结论，绝不来回互聊）；
     - MAX_CHARS_PER_ROLE = 88（单人单轮硬限 88 字，自动清洗寒暄废话）；
     - MAX_TOTAL_CHARS = 320（全员发言总字数硬上限）。
  3. 零延迟离线可用 + 可选工具建议联动：
     - 无需显卡或云端即可在 <20ms 内完成结构化分工推演；
     - 自动识别任务是否涉及电脑控制 / 外部技能，返回 suggested_action 供用户一键执行。
"""

from __future__ import annotations

import re
import time
from typing import Any

MAX_ROUNDS = 1
MAX_CHARS_PER_ROLE = 88
MAX_TOTAL_CHARS = 320

ROLES: list[dict[str, str]] = [
    {
        "id": "academy",
        "name": "时迁",
        "title": "统筹拆解",
        "portrait": "/skins/academy/front.png",
    },
    {
        "id": "miko",
        "name": "玖曦",
        "title": "风控核验",
        "portrait": "/skins/miko/front.png",
    },
    {
        "id": "slugger",
        "name": "妙然",
        "title": "执行落地",
        "portrait": "/skins/slugger/front.png",
    },
]

_CHATTER_FILLERS = re.compile(
    r"(?:哈哈+|嘿嘿+|好的呢|太棒了|我觉得你说得对|赞同你的观点|辛苦啦|加油哦|嗯嗯+)[！!。，,\s]*"
)

# 轻量任务分类与电脑动作建议映射
_TASK_PATTERNS: list[tuple[str, re.Pattern[str], dict[str, Any]]] = [
    (
        "pc_check",
        re.compile(r"体检|卡顿|内存|CPU|显卡|性能|慢|电脑状态|耗电", re.I),
        {
            "academy": "先摸底本机 CPU、内存和磁盘占用，再决定是否切低能耗与清理缓存。",
            "miko": "仅执行只读体检，不改系统配置；若已开急停则只给排查清单。",
            "slugger": "立刻跑「电脑一键体检」并按需点「一键释放内存」，30 秒内确认瓶颈。",
            "action": {"text": "帮我体检一下电脑", "tool": "pc_sys_info", "label": "执行电脑一键体检"},
        },
    ),
    (
        "pc_action",
        re.compile(r"截屏|截图|打开|记事本|计算器|浏览器|音量|静音|锁屏|剪贴板", re.I),
        {
            "academy": "确认这是明确电脑指令，拆成「参数校验 → 安全分级 → 执行回执」三步。",
            "miko": "核验电脑总开关、白名单与持久约束；中/高危项必须弹窗等你同意再动手。",
            "slugger": "走自主路由直接调对应 pc_control 工具，拿到回执后简短回报结果。",
            "action": {"text": "", "tool": "auto_act", "label": "按安全门执行该电脑指令"},
        },
    ),
    (
        "voice_audio",
        re.compile(r"语音|克隆|voicestudio|声音|音色|朗读|说话", re.I),
        {
            "academy": "先核查 VoiceStudio（localhost:3900）在线状态，再决定走实时克隆或语音包。",
            "miko": "不强拉重型本地显存服务；连不上时必须秒级回落「小狗」语音包，防止静音。",
            "slugger": "去控制台点「连通并启用 VoiceStudio」并试播一句，验证延迟与音色。",
            "action": {"text": "", "tool": "voicestudio_check", "label": "检测 VoiceStudio 连通性"},
        },
    ),
    (
        "sleep_mem",
        re.compile(r"睡眠|记忆|整理|去重|备份|快照", re.I),
        {
            "academy": "先看记忆库事实条数与重复组数，确认有堆积再触发睡眠整理。",
            "miko": "整理前强制生成安全快照，保留随时回滚能力，避免误删有效记忆。",
            "slugger": "打开「睡眠计划成果检查」核对重复组，必要时按 Alt+S 执行去重整理。",
            "action": {"text": "", "tool": "sleep_report", "label": "查看睡眠计划成果"},
        },
    ),
    (
        "plan_work",
        re.compile(r"规划|方案|写作|代码|排查|优化|总结|整理|安排|工作", re.I),
        {
            "academy": "把任务切成「明确目标 → 核心产出 → 验收标准」三段，先做最关键的一步。",
            "miko": "只留必要步骤，砍掉无关返工；涉及外部接口或写文件先备份再执行。",
            "slugger": "马上先产出第一版可运行/可审阅的最小成果，验证通过后再迭代细化。",
            "action": None,
        },
    ),
]


def _trim_line(text: str, limit: int = MAX_CHARS_PER_ROLE) -> str:
    s = _CHATTER_FILLERS.sub("", str(text or "")).strip()
    s = re.sub(r"\s+", " ", s)
    if len(s) > limit:
        s = s[: limit - 1].rstrip("，,；;、") + "…"
    return s


def run_triform_council(
    task: str,
    *,
    pc_killswitch: bool = False,
    persistent_constraints: list[str] | None = None,
    eco_mode: bool = False,
) -> dict[str, Any]:
    """执行一轮受控的三态千逐分工协作（绝不过度聊天）。"""
    t0 = time.monotonic()
    clean_task = re.sub(r"\s+", " ", str(task or "").strip())[:180]
    if not clean_task:
        return {"ok": False, "message": "请先输入需要三个千逐一起分工处理的任务。"}

    constraints = [str(c).strip() for c in (persistent_constraints or []) if str(c).strip()]
    matched_kind = "general"
    tpl: dict[str, Any] | None = None
    for kind, pat, data in _TASK_PATTERNS:
        if pat.search(clean_task):
            matched_kind = kind
            tpl = data
            break

    short_goal = clean_task[:26] + ("…" if len(clean_task) > 26 else "")
    if tpl is not None:
        s_acad = f"围绕「{short_goal}」：{tpl['academy']}"
        s_miko = tpl["miko"]
        s_slug = tpl["slugger"]
        suggested = dict(tpl["action"]) if isinstance(tpl.get("action"), dict) else None
        if suggested and suggested.get("tool") == "auto_act":
            suggested["text"] = clean_task
    else:
        s_acad = f"围绕「{short_goal}」，先明确期望输出，再按 2~3 个可执行动作推进。"
        s_miko = "先确认边界与依赖，避免盲目修改已有文件或触发未授权外发。"
        s_slug = "我直接按最小闭环落地第一步，做好后立即给你核对结果。"
        suggested = None

    # 结合当前真实安全约束，玖曦实时给出精确风控提示
    if pc_killswitch:
        s_miko = "当前电脑控制已熔断（Alt+K），本次仅做方案与只读分析，不触碰本机操作。"
        if suggested and suggested.get("tool") in ("pc_sys_info", "auto_act"):
            suggested = None
    elif constraints:
        c_tag = "、".join(constraints[:2])
        s_miko = _trim_line(f"已生效约束「{c_tag}」；{s_miko}", MAX_CHARS_PER_ROLE)

    if eco_mode:
        s_slug = _trim_line(f"低能耗优先：{s_slug}", MAX_CHARS_PER_ROLE)

    messages = [
        {
            "role_id": ROLES[0]["id"],
            "name": ROLES[0]["name"],
            "title": ROLES[0]["title"],
            "portrait": ROLES[0]["portrait"],
            "text": _trim_line(s_acad, MAX_CHARS_PER_ROLE),
        },
        {
            "role_id": ROLES[1]["id"],
            "name": ROLES[1]["name"],
            "title": ROLES[1]["title"],
            "portrait": ROLES[1]["portrait"],
            "text": _trim_line(s_miko, MAX_CHARS_PER_ROLE),
        },
        {
            "role_id": ROLES[2]["id"],
            "name": ROLES[2]["name"],
            "title": ROLES[2]["title"],
            "portrait": ROLES[2]["portrait"],
            "text": _trim_line(s_slug, MAX_CHARS_PER_ROLE),
        },
    ]

    # 二次总字数护栏（保证总字数 <= MAX_TOTAL_CHARS）
    total_chars = sum(len(m["text"]) for m in messages)
    if total_chars > MAX_TOTAL_CHARS:
        per_cap = max(40, MAX_TOTAL_CHARS // 3)
        for m in messages:
            m["text"] = _trim_line(m["text"], per_cap)
        total_chars = sum(len(m["text"]) for m in messages)

    conclusion = _trim_line(
        f"分工结论：时迁定主线，玖曦把控安全边界，妙然立即按「{short_goal}」推进落地。",
        96,
    )
    ms = int((time.monotonic() - t0) * 1000)

    return {
        "ok": True,
        "mode": "super_council",
        "kind": matched_kind,
        "rounds": MAX_ROUNDS,
        "max_rounds": MAX_ROUNDS,
        "total_chars": total_chars,
        "task": clean_task,
        "messages": messages,
        "conclusion": conclusion,
        "suggested_action": suggested,
        "ms": ms,
    }
