"""方向 C · 邮件规则预筛（M5 内核第一块）。

计划书 §7：发件人白名单优先，先剔除验证码/账单/营销号；外部文本永不落盘正文。
本模块只做"该不该进入抽取"的判定，**不读邮箱、不联网、不存正文**。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

ACTION_KEEP = "keep"
ACTION_DROP = "drop"

CODE_HINTS = ("验证码", "校验码", "动态码", "动态密码", "verification code", "passcode", "one-time code", "otp")
MARKETING_HINTS = ("退订", "取消订阅", "unsubscribe", "促销", "限时", "优惠券", "折扣", "领取", "下单立减", "会员日")
NOTICE_SENDER_HINTS = ("noreply", "no-reply", "donotreply", "do-not-reply", "notification", "mailer-daemon", "postmaster")
BILLING_HINTS = ("账单", "对账单", "invoice", "receipt", "还款", "扣款", "话费")

# 4–8 位独立数字：验证码的典型形态（不匹配长数字串里的片段）
CODE_SHAPE = re.compile(r"(?<![\d])\d{4,8}(?![\d])")


@dataclass(frozen=True)
class MailMeta:
    sender: str
    subject: str
    snippet: str = ""

    def text(self) -> str:
        return f"{self.subject}\n{self.snippet}".lower()


@dataclass(frozen=True)
class Verdict:
    action: str
    rule: str
    reason: str

    @property
    def keep(self) -> bool:
        return self.action == ACTION_KEEP


def _sender_addr(sender: str) -> str:
    m = re.search(r"<([^>]+)>", sender)
    return (m.group(1) if m else sender).strip().lower()


def classify(meta: MailMeta, *, whitelist: tuple[str, ...] = ()) -> Verdict:
    """返回 keep/drop。白名单优先级最高，其余按验证码 → 营销 → 通知号 → 账单 顺序剔除。"""
    addr = _sender_addr(meta.sender)
    text = meta.text()

    for w in whitelist:
        if w and (w.lower() in addr or w.lower() in meta.sender.lower()):
            return Verdict(ACTION_KEEP, "whitelist", f"发件人在白名单：{w}")

    if any(h in text for h in CODE_HINTS) and CODE_SHAPE.search(meta.subject + " " + meta.snippet):
        return Verdict(ACTION_DROP, "verification_code", "疑似验证码邮件（含提示词 + 4–8 位数字）")
    if any(h in text for h in CODE_HINTS):
        return Verdict(ACTION_DROP, "verification_code", "疑似验证码邮件（含验证码提示词）")

    if any(h in text for h in MARKETING_HINTS):
        return Verdict(ACTION_DROP, "marketing", "疑似营销邮件（含退订/促销类词）")

    if any(h in addr for h in NOTICE_SENDER_HINTS):
        return Verdict(ACTION_DROP, "system_notice", "系统通知类发件地址")

    if any(h in text for h in BILLING_HINTS):
        return Verdict(ACTION_DROP, "billing", "账单/回执类邮件，不含承诺")

    return Verdict(ACTION_KEEP, "default", "未被规则剔除，进入抽取")
