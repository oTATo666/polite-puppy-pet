# -*- coding: utf-8 -*-
"""三形态自动切换纯函数模块（批次 C · C2）。

放在 01_程序/ 根目录（严禁放进 puppy_agent/）。
只接收数值/枚举信号（阶段、步数、字数、是否有附件），绝不读取或存储任何用户输入文本。
"""
from __future__ import annotations

FORM_CONST = {
    "long_text_chars": 300,   # 严格大于才算长文：300 不算，301 算
    "min_dwell_s": 45,        # 同一形态最短停留秒数
    "manual_pause_s": 600,    # 手动选择后自动暂停秒数
    "idle_form": "slugger",   # 自动形态开启时的空闲默认形态（妙然）
    "turn_hold_s": 5,         # 回合结束后保留回合信号的秒数
    "forms": ("academy", "miko", "slugger"),
}


def pick_form(sig: dict, mem: dict, now: float, auto_on: bool, saved: str) -> tuple[str, str]:
    """返回 (form, reason)。纯函数：无 I/O、无全局状态、不修改入参、不读任何正文。

    sig = {"phase": str, "steps_total": int, "input_chars": int, "has_attachment": bool}
    mem = {"current": str, "since": float, "manual_until": float}
    reason ∈ {"off", "manual_pause", "frozen", "dwell", "miko", "academy", "idle", "same"}
    """
    forms = FORM_CONST["forms"]
    saved_form = saved if saved in forms else "academy"
    cur = mem.get("current") if mem.get("current") in forms else saved_form

    # 1) 自动形态关闭 → 始终使用用户保存的皮肤
    if not auto_on:
        return (saved_form, "off")

    # 2) 手动选择后的暂停期
    if now < float(mem.get("manual_until", 0.0)):
        return (cur, "manual_pause")

    # 3) 等待确认期间冻结形态
    phase = str(sig.get("phase") or "idle")
    if phase == "waiting_confirm":
        return (cur, "frozen")

    # 4) 候选形态判定（玖曦 > 时迁 > 妙然）
    steps_total = int(sig.get("steps_total") or 0)
    input_chars = int(sig.get("input_chars") or 0)
    has_attachment = bool(sig.get("has_attachment", False))

    if phase in ("thinking", "acting") and steps_total >= 2:
        cand = "miko"
        cand_reason = "miko"
    elif input_chars > FORM_CONST["long_text_chars"] or has_attachment:
        cand = "academy"
        cand_reason = "academy"
    else:
        cand = FORM_CONST["idle_form"]
        cand_reason = "idle"

    # 5) 与当前形态相同
    if cand == cur:
        return (cur, "same")

    # 6) 最短停留防抖
    since = float(mem.get("since", 0.0))
    if (now - since) < FORM_CONST["min_dwell_s"]:
        return (cur, "dwell")

    # 7) 切入新形态
    return (cand, cand_reason)
