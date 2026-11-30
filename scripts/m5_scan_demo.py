"""M5 离线演练：扫一个目录里的邮件文本，走「预筛 → 抽取 → 入账」全链路。

不联网、不碰 IMAP、不读真实邮箱。用于在接真实 IMAP 之前，
验证规则链路与账本写入是否正确（也方便测试组造样本复现）。

用法：
    python scripts/m5_scan_demo.py <邮件目录> [--db <sqlite 路径>]
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.commitments import extract, prefilter, store  # noqa: E402
from app.core import db  # noqa: E402


def parse_mail(text: str) -> dict:
    """极简头解析：From / Date / Subject / Message-ID + 空行后的正文。"""
    head, _, body = text.replace("\r\n", "\n").partition("\n\n")
    meta: dict[str, str] = {}
    for line in head.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    meta["body"] = body.strip()
    return meta


def mail_date(meta: dict) -> date:
    raw = meta.get("date", "")
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    return date.today()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mail_dir")
    ap.add_argument("--db", default="E:/tmp/m5_demo.db")
    args = ap.parse_args()

    root = Path(args.mail_dir)
    files = sorted(p for p in root.iterdir() if p.suffix.lower() in (".txt", ".eml", ".md"))
    if not files:
        print(f"[m5] 目录内没有邮件样本：{root}")
        return 1

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = db.init_db(db_path)

    print(f"{'文件':<28}{'判 定':<22}{'摘要':<40}{'截止':<12}{'置信'}")
    print("-" * 106)
    kept = dropped = inserted = 0
    for f in files:
        meta = parse_mail(f.read_text(encoding="utf-8", errors="ignore"))
        verdict = prefilter.classify(
            prefilter.MailMeta(meta.get("from", ""), meta.get("subject", ""), meta["body"])
        )
        if not verdict.keep:
            dropped += 1
            print(f"{f.name[:26]:<28}{'DROP/' + verdict.rule:<22}{'-':<40}{'-':<12}{'-'}")
            continue
        kept += 1
        c = extract.extract(
            meta["body"],
            mail_date=mail_date(meta),
            message_id=meta.get("message-id", f.name),
            sender=meta.get("from", ""),
            subject=meta.get("subject", ""),
        )
        if c is None:
            print(f"{f.name[:26]:<28}{'KEEP/无承诺':<22}{'-':<40}{'-':<12}{'-'}")
            continue
        result = store.upsert(conn, c)
        inserted += 1 if result == "inserted" else 0
        print(f"{f.name[:26]:<28}{'KEEP':<22}{c.summary[:38]:<40}{(c.due_at or '—'):<12}{c.confidence:.2f}")

    print("-" * 106)
    print(f"[m5] 文件 {len(files)} · 进入抽取 {kept} · 被规则剔除 {dropped} · 入账 {inserted}")
    print(f"[m5] 待处理承诺（按截止日）:")
    for row in store.list_open(conn):
        print(f"      #{row['id']} {row['due_at'] or '无日期':<12} {row['summary'][:50]}")
    print(f"[m5] 库：{db_path}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
