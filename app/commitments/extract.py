"""方向 C · 承诺抽取（M5 内核第四块，确定性规则版）。

设计约束（计划书 §7）：
- 默认只走**规则/本地小模型**，邮件内容不上云；
- 外部文本永不落盘正文——这里只保留**摘要（≤80 字）+ 截止日 + 发件人 + message_id**；
- 解析不出截止日 ≠ 丢弃：标低置信度交人工确认，绝不编造日期。

本模块不联网、不 import 任何模型库，可完全离线跑。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from app.commitments import dates

MAX_SUMMARY = 80

# 触发词分两档：强（明确要求动作）与弱（可能只是陈述）
STRONG_TRIGGERS = ("务必", "请务必", "麻烦", "需要你", "请你", "记得", "必须")
WEAK_TRIGGERS = ("请", "提交", "交付", "确认", "回复", "审核", "签署", "付款", "回传", "发送", "跟进", "完成", "准备")

# 「把/将 … 发给/交/送」这种无"请"字但明确要求动作的句式（实测漏检过：下周一前把报价发我）
ACTION_PATTERN = re.compile(r"(把|将)[^。！？\n]{0,15}(发给|发我|给我|提交|交付|回传|发送|交|送|传)")

SENTENCE_SPLIT = re.compile(r"[。！？!?\n；;]+")
SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Commitment:
    summary: str
    due_at: str | None
    due_basis: str | None
    source_date: str
    confidence: float
    message_id: str
    sender: str = ""

    @property
    def has_due(self) -> bool:
        return self.due_at is not None


def _summarise(sentence: str) -> str:
    s = SPACE.sub(" ", sentence).strip(" \t，,、：:")
    if len(s) > MAX_SUMMARY:
        s = s[: MAX_SUMMARY - 1] + "…"
    return s


def _candidates(body: str) -> list[str]:
    return [p for p in SENTENCE_SPLIT.split(body) if p and p.strip()]


def extract(
    body: str,
    *,
    mail_date: date,
    message_id: str,
    sender: str = "",
    subject: str = "",
) -> Commitment | None:
    """从正文里找第一条"有动作要求"的句子；能解析出日期就带上，否则标低置信度。"""
    if not body or not body.strip():
        return None

    best: Commitment | None = None
    for sentence in _candidates(body):
        lowered = sentence.lower()
        strong = any(t in sentence for t in STRONG_TRIGGERS)
        weak = any(t in sentence for t in WEAK_TRIGGERS) or bool(ACTION_PATTERN.search(sentence))
        if not (strong or weak):
            continue

        due = dates.parse_due(sentence, mail_date)
        summary = _summarise(sentence)
        if not summary:
            continue

        if due is not None:
            confidence = 0.9 if any(k in sentence for k in ("前", "之前", "截止")) else 0.8
            candidate = Commitment(summary, due.value.isoformat(), due.basis,
                                   mail_date.isoformat(), confidence, message_id, sender)
        else:
            confidence = 0.5 if strong else 0.35
            candidate = Commitment(summary, None, None, mail_date.isoformat(),
                                   confidence, message_id, sender)

        if best is None or candidate.confidence > best.confidence:
            best = candidate
            if candidate.has_due and candidate.confidence >= 0.8:
                break   # 已找到"有明确日期的高置信句"，不再往下找
        _ = lowered
    return best
