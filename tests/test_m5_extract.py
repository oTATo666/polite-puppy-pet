"""M5 内核第四/五块：承诺抽取（确定性规则）与入账（去重/排序/snooze）。"""
from __future__ import annotations

from datetime import date

import pytest

from app.commitments import extract, store
from app.commitments.extract import Commitment
from app.core import db

BASE = date(2026, 11, 30)


# ---------------- 抽取 ----------------

def test_extract_with_absolute_date():
    c = extract.extract("请务必在 2026-12-05 前回传签字版。", mail_date=BASE, message_id="m1")
    assert c is not None
    assert c.due_at == "2026-12-05"
    assert c.confidence == 0.9, "含'前'的明确截止应给最高置信"
    assert c.due_basis and "2026-12-05" in c.due_basis


def test_extract_relative_weekday_uses_mail_date():
    c = extract.extract("下周一前把报价发我。", mail_date=BASE, message_id="m2")
    assert c.due_at == "2026-12-07"


def test_extract_without_date_is_low_confidence_not_dropped():
    c = extract.extract("麻烦尽快看一下这份方案。", mail_date=BASE, message_id="m3")
    assert c is not None and c.due_at is None
    assert c.confidence <= 0.5


def test_extract_ignores_sentences_without_trigger():
    assert extract.extract("今天天气不错，项目进展顺利。", mail_date=BASE, message_id="m4") is None


def test_extract_empty_body_returns_none():
    assert extract.extract("   \n ", mail_date=BASE, message_id="m5") is None


def test_summary_is_truncated_to_80_chars():
    long_sentence = "请" + "务必" * 100 + "在 2026-12-05 前完成"
    c = extract.extract(long_sentence, mail_date=BASE, message_id="m6")
    assert c is not None and len(c.summary) <= 80
    assert c.summary.endswith("…")


def test_extract_prefers_dated_sentence_over_undated():
    body = "麻烦看一下这个。\n另外请在 2026-12-09 前把回执发回。"
    c = extract.extract(body, mail_date=BASE, message_id="m7")
    assert c.due_at == "2026-12-09"


def test_extract_keeps_message_id_and_sender():
    c = extract.extract("请确认。", mail_date=BASE, message_id="abc@x", sender="boss@corp.com")
    assert c.message_id == "abc@x" and c.sender == "boss@corp.com"


def test_extract_does_not_invent_dates():
    c = extract.extract("请尽早处理。", mail_date=BASE, message_id="m8")
    assert c.due_at is None and c.due_basis is None


# ---------------- 入账 ----------------

@pytest.fixture()
def conn(tmp_path):
    c = db.init_db(tmp_path / "c.db")
    yield c
    c.close()


def _c(summary="回传签字版", due="2026-12-05", mid="m1", conf=0.9):
    return Commitment(summary, due, "2026-12-05 前", "2026-11-30", conf, mid, "a@b.com")


def test_upsert_inserts(conn):
    assert store.upsert(conn, _c()) == "inserted"
    assert len(store.list_open(conn)) == 1


def test_upsert_deduplicates_same_message_and_summary(conn):
    store.upsert(conn, _c())
    assert store.upsert(conn, _c()) == "duplicate"
    assert conn.execute("SELECT COUNT(*) FROM commitments").fetchone()[0] == 1


def test_upsert_allows_same_summary_from_different_mail(conn):
    store.upsert(conn, _c(mid="m1"))
    assert store.upsert(conn, _c(mid="m2")) == "inserted"


def test_list_open_excludes_done_and_dismissed(conn):
    store.upsert(conn, _c(mid="m1"))
    store.upsert(conn, _c(summary="另一件事", mid="m2"))
    ids = [r["id"] for r in store.list_open(conn)]
    store.set_status(conn, ids[0], "done")
    store.set_status(conn, ids[1], "dismissed")
    assert store.list_open(conn) == []


def test_list_open_respects_snooze(conn):
    store.upsert(conn, _c())
    cid = store.list_open(conn)[0]["id"]
    store.snooze(conn, cid, "2099-01-01T00:00:00")
    assert store.list_open(conn) == []
    assert len(store.list_open(conn, now_iso="2100-01-01T00:00:00")) == 1


def test_list_open_orders_dated_first(conn):
    store.upsert(conn, _c(summary="无日期", due=None, mid="m1"))
    store.upsert(conn, _c(summary="晚", due="2026-12-20", mid="m2"))
    store.upsert(conn, _c(summary="早", due="2026-12-01", mid="m3"))
    assert [r["summary"] for r in store.list_open(conn)] == ["早", "晚", "无日期"]


def test_set_status_rejects_invalid(conn):
    store.upsert(conn, _c())
    cid = store.list_open(conn)[0]["id"]
    with pytest.raises(ValueError):
        store.set_status(conn, cid, "bogus")


def test_count_by_status(conn):
    store.upsert(conn, _c(mid="m1"))
    store.upsert(conn, _c(summary="x", mid="m2"))
    assert store.count_by_status(conn) == {"candidate": 2}
