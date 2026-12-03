# -*- coding: utf-8 -*-
"""Evo² 轻量本地活人感审校器（Persona Reflector）
================================================

灵感来源：Evo²（Proposer-Reflector 角色一致性反思机制），结合《礼貌小狗·千逐》
7,695 条真实对话基线与「一源三态（时迁 / 玖曦 / 妙然）」人格画像，纯本地零网络
调用（<1ms），在输出前拦截 AI 客服腔、防止 OOC 越界、并阻断原始聊天记录外显。

对外接口：
  reflect_reply(reply, role="academy", strict_miko=True) -> dict
  audit_reply(reply, role="academy") -> dict
"""

from __future__ import annotations

import re

# 通用 AI 客服腔 / 模板化套话（拦截并清理）
_CLICHE_PATTERNS = [
    re.compile(r"^(?:您好[！!，,。.\s]*|你好呀[！!，,。.\s]*)"),
    re.compile(r"(?:很|非常)高兴为您服务[！!。.\s]*"),
    re.compile(r"请问还有什么(?:我可以|能)?帮(?:到)?您(?:的吗)?[？?！!。.\s]*"),
    re.compile(r"如果您还有任何(?:其他)?问题[，,]?(?:请)?随时(?:告诉|联系|问)我[！!。.\s]*"),
    re.compile(r"有任何问题(?:都可以)?随时问我[！!。.\s]*"),
    re.compile(r"希望(?:以上|这些)(?:信息|内容|建议)?对您有所?帮助[！!。.\s]*"),
    re.compile(r"感谢您的(?:理解|支持|耐心|信任)(?:与支持|与配合)?[！!。.\s]*"),
    re.compile(r"非常抱歉给您带来(?:了)?不便[！!。.\s]*"),
    re.compile(r"作为(?:一个)?(?:人工智能|AI|语言模型|AI助手)[，,]?"),
    re.compile(r"^(?:综上所述|总而言之|需要注意的是|总结如下|具体如下)[，,：:]\s*"),
    re.compile(r"希望这能帮到您[！!。.\s]*"),
]

# 禁止外显原始聊天记录的元话术（只保留态度，不背诵原话）
_RAW_LOG_LEAK_PATTERNS = [
    re.compile(r"(?:根据|按照|查到)(?:我们)?(?:之前的)?聊天记录[，,：:]?"),
    re.compile(r"你在\s*\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*说过[：:]?"),
]

# 玖曦（miko）禁用的甜腻/撒娇符号与语气词
_MIKO_SWEET_EMOJIS = re.compile(
    r"[💕❤️💖💗💓💘💝🥰😘😍😊😄😁🤗🌸✨🌟⭐🎀🐾]+"
)
_MIKO_SOFT_PARTICLES = re.compile(r"[~～]+")
_MIKO_TAIL_SOFT = re.compile(r"(?:啦|呀|呢|喔|哦|嘛|哟)(?=[。！？!?]|$)")

# 妙然（slugger）禁用的公文腔连接词
_SLUGGER_STIFF_PATTERNS = [
    re.compile(r"(?:综上所述|总而言之|由此可见|值得注意的是)[，,：:]?"),
]


def _normalize_role(role: str) -> str:
    r = str(role or "academy").strip().lower()
    if r in ("miko", "jiuxi", "玖曦"):
        return "miko"
    if r in ("slugger", "miaoran", "妙然"):
        return "slugger"
    return "academy"


def audit_reply(reply: str, role: str = "academy") -> dict:
    """只检测不改写，返回 OOC 诊断报告（供测试与设置页体检）。"""
    text = str(reply or "").strip()
    r = _normalize_role(role)
    issues: list[str] = []
    for pat in _CLICHE_PATTERNS:
        if pat.search(text):
            issues.append("ai_cliche")
            break
    for pat in _RAW_LOG_LEAK_PATTERNS:
        if pat.search(text):
            issues.append("raw_log_leak")
            break
    if r == "miko":
        if _MIKO_SWEET_EMOJIS.search(text) or _MIKO_SOFT_PARTICLES.search(text):
            issues.append("miko_too_sweet")
        if len(text) > 24:
            issues.append("miko_too_verbose")
    elif r == "slugger":
        for pat in _SLUGGER_STIFF_PATTERNS:
            if pat.search(text):
                issues.append("slugger_too_stiff")
                break
    score = min(1.0, round(0.35 * len(issues), 2))
    return {"role": r, "issues": issues, "ooc_score": score, "passed": len(issues) == 0}


def _condense_miko(text: str, max_len: int = 18) -> str:
    """把冗长话术压成玖曦风格的短冷直给句（≤max_len 字，保留核心动作/结论）。"""
    t = text.strip()
    if len(t) <= max_len:
        return t
    # 按句号/分号/感叹号/问号/逗号切出最核心的首句
    parts = [p.strip() for p in re.split(r"[。！？!?；;\n]+", t) if p.strip()]
    if parts:
        first = parts[0]
        if len(first) <= max_len:
            return first + ("。" if first[-1] not in "。！？!?" else "")
        clauses = [c.strip() for c in re.split(r"[，,、]+", first) if c.strip()]
        if clauses:
            acc = clauses[0]
            for c in clauses[1:]:
                if len(acc) + 1 + len(c) <= max_len:
                    acc = acc + "，" + c
                else:
                    break
            if len(acc) <= max_len:
                return acc + ("。" if acc[-1] not in "。！？!?" else "")
    return t[:max_len].rstrip("，,、：: ") + "。"


def reflect_reply(reply: str, role: str = "academy", strict_miko: bool = True) -> dict:
    """执行轻量本地反思审校，返回修正后的回复与改动原因。"""
    orig = str(reply or "")
    text = orig.strip()
    r = _normalize_role(role)
    if not text:
        return {"reply": orig, "changed": False, "role": r, "reasons": [], "ooc_score": 0.0}

    before = audit_reply(text, r)
    reasons: list[str] = []

    # 1) 清理 AI 客服腔
    cleaned = text
    for pat in _CLICHE_PATTERNS:
        cleaned = pat.sub("", cleaned)
    if cleaned != text:
        reasons.append("stripped_ai_cliche")
        text = cleaned.strip()

    # 2) 清理原始聊天记录外显元话术
    cleaned = text
    for pat in _RAW_LOG_LEAK_PATTERNS:
        cleaned = pat.sub("", cleaned)
    if cleaned != text:
        reasons.append("blocked_raw_log_leak")
        text = cleaned.strip()

    # 3) 按角色执行风格守卫
    if r == "miko":
        cleaned = _MIKO_SWEET_EMOJIS.sub("", text)
        cleaned = _MIKO_SOFT_PARTICLES.sub("。", cleaned)
        cleaned = _MIKO_TAIL_SOFT.sub("", cleaned)
        cleaned = re.sub(r"[！!]{2,}", "。", cleaned)
        cleaned = re.sub(r"。", "。", cleaned).strip()
        if cleaned != text:
            reasons.append("miko_cold_tone")
            text = cleaned
        if strict_miko and len(text) > 22:
            text = _condense_miko(text, max_len=18)
            reasons.append("miko_taciturn_trim")
        if not text:
            text = "行，别废话。"
            reasons.append("miko_fallback")
    elif r == "slugger":
        cleaned = text
        for pat in _SLUGGER_STIFF_PATTERNS:
            cleaned = pat.sub("", cleaned)
        if cleaned != text:
            reasons.append("slugger_casual_tone")
            text = cleaned.strip()
        if not text:
            text = "中，交给我。"
            reasons.append("slugger_fallback")
    else:  # academy (时迁)
        if not text:
            text = "已处理好。"
            reasons.append("academy_fallback")

    text = re.sub(r"\s{2,}", " ", text).strip()
    changed = (text != orig.strip())
    return {
        "reply": text,
        "changed": changed,
        "role": r,
        "reasons": reasons,
        "ooc_score": before["ooc_score"],
    }
