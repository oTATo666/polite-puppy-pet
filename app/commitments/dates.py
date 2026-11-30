"""方向 C · 相对日期解析（M5 内核第二块）。

计划书 §7 铁律：**相对日期严格以邮件 `Date` 头为基准解析并记录 `due_basis`**，
不得用"处理当天"当基准——否则补跑历史邮件会整体漂移。

只解析明确支持的表达；不认识的一律返回 None，交给人工判定，绝不猜。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

WEEKDAY_CHARS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

CONF_HIGH = "high"
CONF_MEDIUM = "medium"


@dataclass(frozen=True)
class DueDate:
    value: date
    basis: str          # 原始表达，落库到 due_basis
    confidence: str


def _mk(value: date, basis: str, confidence: str = CONF_HIGH) -> DueDate:
    return DueDate(value=value, basis=basis, confidence=confidence)


def _month_day(s: str, base: date) -> DueDate | None:
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", s)
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    try:
        candidate = date(base.year, month, day)
    except ValueError:
        return None
    if candidate < base:                      # 已过的月日 → 视为明年
        try:
            candidate = date(base.year + 1, month, day)
        except ValueError:
            return None
    return _mk(candidate, m.group(0), CONF_MEDIUM)


def _absolute(s: str) -> DueDate | None:
    m = re.search(r"(20\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})", s)
    if not m:
        return None
    try:
        value = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return _mk(value, m.group(0), CONF_HIGH)


def _relative_days(s: str, base: date) -> DueDate | None:
    if "后天" in s:
        return _mk(base + timedelta(days=2), "后天", CONF_MEDIUM)
    if "明天" in s or "明日" in s:
        return _mk(base + timedelta(days=1), "明天", CONF_MEDIUM)
    if "今天" in s or "今日" in s:
        return _mk(base, "今天", CONF_MEDIUM)
    m = re.search(r"(\d{1,3})\s*天\s*(?:内|以内|后|之后)", s)
    if m:
        return _mk(base + timedelta(days=int(m.group(1))), m.group(0), CONF_MEDIUM)
    return None


def _weekday(s: str, base: date) -> DueDate | None:
    m = re.search(r"(下|下个|这|本)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天])", s)
    if not m:
        return None
    target = WEEKDAY_CHARS[m.group(2)]
    prefix = m.group(1) or ""
    monday = base - timedelta(days=base.weekday())

    if prefix.startswith("下"):
        delta = 7 + target - 0
        return _mk(monday + timedelta(days=delta), m.group(0), CONF_MEDIUM)
    if prefix in ("这", "本"):
        return _mk(monday + timedelta(days=target), m.group(0), CONF_MEDIUM)
    # 裸"周三"：取未来最近的周三（含今天）
    offset = (target - base.weekday()) % 7
    return _mk(base + timedelta(days=offset), m.group(0), CONF_MEDIUM)


def parse_due(text: str, base: date) -> DueDate | None:
    """按优先级解析：绝对日期 > 月日 > 相对天 > 周几。解析不出返回 None。"""
    if not text or not isinstance(text, str):
        return None
    s = text.strip()
    return _absolute(s) or _month_day(s, base) or _relative_days(s, base) or _weekday(s, base)
