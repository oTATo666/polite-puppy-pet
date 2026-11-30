"""M5 方向 C 内核：规则预筛、相对日期（以邮件 Date 为基准）、评测门槛与切分。"""
from __future__ import annotations

from datetime import date

import pytest

from app.commitments import dates, metrics, prefilter

BASE = date(2026, 11, 30)   # 周一


# ---------------- 预筛 ----------------

def test_whitelist_beats_marketing():
    meta = prefilter.MailMeta("老板 <boss@corp.com>", "限时优惠，请审批", "退订回T")
    v = prefilter.classify(meta, whitelist=("boss@corp.com",))
    assert v.keep is True and v.rule == "whitelist"


def test_verification_code_dropped():
    meta = prefilter.MailMeta("service@x.com", "您的验证码是 483920", "5 分钟内有效")
    v = prefilter.classify(meta)
    assert v.action == prefilter.ACTION_DROP and v.rule == "verification_code"


def test_verification_hint_without_digits_still_dropped():
    meta = prefilter.MailMeta("service@x.com", "请查收校验码", "")
    assert prefilter.classify(meta).rule == "verification_code"


def test_marketing_dropped():
    meta = prefilter.MailMeta("shop@x.com", "会员日 限时 折扣", "点此退订")
    assert prefilter.classify(meta).rule == "marketing"


def test_system_sender_dropped():
    meta = prefilter.MailMeta("noreply@github.com", "New login to your account", "")
    assert prefilter.classify(meta).rule == "system_notice"


def test_billing_dropped():
    meta = prefilter.MailMeta("finance@x.com", "11 月账单已出", "本期扣款 88 元")
    assert prefilter.classify(meta).rule == "billing"


def test_normal_mail_kept():
    meta = prefilter.MailMeta("client@corp.com", "合同周五前需要你确认", "麻烦看下附件")
    v = prefilter.classify(meta)
    assert v.keep is True and v.rule == "default"


def test_long_order_number_is_not_a_verification_code():
    meta = prefilter.MailMeta("shop@x.com", "订单 202611300001 已发货", "预计三天内送达")
    assert prefilter.classify(meta).action == prefilter.ACTION_KEEP


# ---------------- 日期 ----------------

def test_absolute_date():
    d = dates.parse_due("请在 2026-12-05 前完成", BASE)
    assert d.value == date(2026, 12, 5) and d.confidence == dates.CONF_HIGH


def test_absolute_date_ignores_bad_calendar():
    assert dates.parse_due("2026-02-30 交付", BASE) is None


def test_month_day_rolls_to_next_year_when_past():
    d = dates.parse_due("5月20日之前", BASE)
    assert d.value == date(2027, 5, 20), "已过的月日应视为明年，而不是今年"


def test_relative_today_tomorrow_aftertomorrow():
    assert dates.parse_due("今天要", BASE).value == BASE
    assert dates.parse_due("明天交", BASE).value == date(2026, 12, 1)
    assert dates.parse_due("后天交", BASE).value == date(2026, 12, 2)


def test_days_later():
    assert dates.parse_due("3 天内回复", BASE).value == date(2026, 12, 3)
    assert dates.parse_due("7天后", BASE).value == date(2026, 12, 7)


def test_next_week_weekday():
    d = dates.parse_due("下周一给我", BASE)
    assert d.value == date(2026, 12, 7)


def test_this_week_weekday_and_bare_weekday():
    assert dates.parse_due("这周三", BASE).value == date(2026, 12, 2)
    assert dates.parse_due("周三前", BASE).value == date(2026, 12, 2)


def test_unknown_expression_returns_none():
    assert dates.parse_due("尽快", BASE) is None
    assert dates.parse_due("", BASE) is None


def test_basis_is_the_original_expression():
    d = dates.parse_due("下周一给我", BASE)
    assert "下周一" in d.basis, "due_basis 必须记录原始表达，便于人工复核"


def test_base_is_email_date_not_today():
    """同一句话在不同基准日必须得到不同结果——防止"用处理当天当基准"的经典错误。"""
    later = dates.parse_due("明天交", date(2026, 12, 20))
    assert later.value == date(2026, 12, 21)


# ---------------- 评测门槛 ----------------

def test_perfect_match_passes_gate():
    m = metrics.evaluate({"a", "b"}, {"a", "b"})
    g = metrics.meets_gate(m)
    assert m.recall == 1.0 and m.precision == 1.0
    assert g.ok is True and g.decision == "model"


def test_low_recall_degrades():
    m = metrics.evaluate({"a"}, {"a", "b", "c", "d", "e"})   # 召回 20%
    g = metrics.meets_gate(m)
    assert g.ok is False and g.decision == "degrade"
    assert any("召回" in r for r in g.reasons)


def test_low_precision_degrades():
    m = metrics.evaluate({"a", "b", "c", "d"}, {"a"})         # 精确 25%
    g = metrics.meets_gate(m)
    assert g.ok is False and any("精确" in r for r in g.reasons)


def test_empty_gold_is_not_evaluable():
    m = metrics.evaluate({"a"}, set())
    assert m.evaluable is False
    assert metrics.meets_gate(m).ok is False


# ---------------- 数据集切分 ----------------

def test_split_is_deterministic_and_disjoint():
    items = [f"mail_{i}" for i in range(20)]
    dev1, hold1 = metrics.split(items)
    dev2, hold2 = metrics.split(items)
    assert (dev1, hold1) == (dev2, hold2), "同输入必须同切分"
    assert set(dev1) & set(hold1) == set()
    assert len(dev1) + len(hold1) == 20
    assert len(hold1) == 5


def test_split_rejects_bad_ratio():
    with pytest.raises(ValueError):
        metrics.split(["a"], holdout_ratio=1.5)
