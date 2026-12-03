"""方向 C · 只读 IMAP 承诺拉取器（M5 真实系统接线）。

安全与隐私红线：
- 严格只读：仅读 INBOX，fetch 强制 `mark_seen=False`（底层 BODY.PEEK，绝不改动已读状态）；
- 绝不下载附件；单封仅截取首段纯文本 ≤4KB（MAX_BODY_BYTES = 4096）；
- 邮件正文**永不落盘**：正文仅在内存里走规则预筛（prefilter）与规则抽取（extract），
  仅把候选摘要/截止日/依据/message_id 写入 `commitments`（status='candidate'），
  由用户在 Next 副驾抽屉「承诺账本」页人工勾选确认（遵守 v4.2 §7.4 退路规则）；
- 凭据严格从 `app/core/secrets.py`（keyring）读取，零明文落盘；
- 持久化 `mail_cursor`（account_key, uidvalidity, last_uid, updated_at），UIDVALIDITY 变更时自动重置；
- 兼容 QQ（imap.qq.com）与 163（imap.163.com，连接后自动发送 RFC 2971 只读 IMAP ID 命令）。
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable

from app.commitments import extract, prefilter, store
from app.core import secrets
from app.core.db import write_tx

_LOG = logging.getLogger("ppn.imap")

MAX_BODY_BYTES = 4096
DEFAULT_FOLDER = "INBOX"
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# 常见国内邮箱 IMAP 默认主机推断
IMAP_HOST_PRESETS: dict[str, tuple[str, int]] = {
    "qq.com": ("imap.qq.com", 993),
    "foxmail.com": ("imap.qq.com", 993),
    "163.com": ("imap.163.com", 993),
    "126.com": ("imap.126.com", 993),
    "yeah.net": ("imap.yeah.net", 993),
}


def infer_imap_host(account: str, configured_host: str = "") -> tuple[str, int]:
    """优先使用配置中的 imap_host；否则按邮箱域名自动推断 QQ/163 IMAP 地址。"""
    if configured_host and configured_host.strip():
        return configured_host.strip(), 993
    domain = account.rsplit("@", 1)[-1].strip().lower() if "@" in account else ""
    if domain in IMAP_HOST_PRESETS:
        return IMAP_HOST_PRESETS[domain]
    return (f"imap.{domain}", 993) if domain else ("", 993)


def is_netease_imap(host: str) -> bool:
    low = (host or "").strip().lower()
    return any(low.endswith(d) for d in ("163.com", "126.com", "yeah.net"))


def send_netease_imap_id(mailbox: Any) -> bool:
    """163/126 邮箱要求客户端登录后发送 RFC 2971 只读 IMAP ID，否则 SELECT INBOX 会报 Unsafe Login。"""
    client = getattr(mailbox, "client", None)
    if client is None:
        return False
    try:
        import imaplib

        if "ID" not in getattr(imaplib, "Commands", {}):
            imaplib.Commands["ID"] = ("AUTH", "SELECTED")
        id_args = '("name" "PolitePuppyNext" "version" "4.2" "vendor" "PolitePuppyNext")'
        if hasattr(client, "_simple_command"):
            client._simple_command("ID", id_args)
            return True
        if hasattr(client, "xatom"):
            client.xatom("ID", id_args)
            return True
    except Exception as exc:  # noqa: BLE001 - ID 失败不阻断后续尝试
        _LOG.warning("发送 163 IMAP ID 命令失败：%s", type(exc).__name__)
    return False


def truncate_plain_text(raw_text: str, *, html_fallback: str = "", max_bytes: int = MAX_BODY_BYTES) -> str:
    """只取首段纯文本并严格截断至 ≤4KB（UTF-8 字节上限），绝不保留附件或超长正文。"""
    text = (raw_text or "").strip()
    if not text and html_fallback:
        text = _HTML_TAG_RE.sub(" ", html_fallback)
        text = re.sub(r"\s+", " ", text).strip()
    encoded = text.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def account_cursor_key(account: str, host: str) -> str:
    """对账号+主机做不可逆短哈希作为 mail_cursor 主键，避免明文邮箱散落日志。"""
    raw = f"{account.strip().lower()}@{host.strip().lower()}".encode("utf-8")
    return "imap:" + hashlib.sha256(raw).hexdigest()[:16]


def load_cursor(conn, account_key: str) -> tuple[int, int] | None:
    row = conn.execute(
        "SELECT uidvalidity, last_uid FROM mail_cursor WHERE account_key=?",
        (account_key,),
    ).fetchone()
    if row is None:
        return None
    return int(row["uidvalidity"]), int(row["last_uid"])


def save_cursor(conn, account_key: str, uidvalidity: int, last_uid: int) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO mail_cursor(account_key, uidvalidity, last_uid, updated_at)"
            " VALUES(?,?,?,?)"
            " ON CONFLICT(account_key) DO UPDATE SET"
            " uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid, updated_at=excluded.updated_at",
            (account_key, int(uidvalidity), int(last_uid), now),
        )


def _get_uidvalidity(mailbox: Any) -> int:
    try:
        client = getattr(mailbox, "client", None)
        if client is not None and hasattr(client, "response"):
            _typ, vals = client.response("UIDVALIDITY")
            if vals and vals[0]:
                raw = vals[0].decode("ascii", errors="ignore") if isinstance(vals[0], bytes) else str(vals[0])
                return int(raw.strip())
    except Exception:  # noqa: BLE001
        pass
    val = getattr(mailbox, "uidvalidity", None)
    return int(val) if isinstance(val, int) else 0


def _default_mailbox_factory(host: str, port: int):
    from imap_tools import MailBox

    return MailBox(host, port=port)


def scan_inbox_readonly(
    conn,
    cfg: dict[str, Any],
    *,
    account: str | None = None,
    auth_code: str | None = None,
    imap_host: str | None = None,
    mailbox_factory: Callable[[str, int], Any] | None = None,
    whitelist: set[str] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """只读增量扫描 INBOX：规则预筛 + 规则抽取 → 候选入 commitments 表（status='candidate'）。

    - 严格 `mark_seen=False`（不改已读状态）；
    - 不下载附件、单封正文仅取首段 ≤4KB 并在内存即弃（永不落盘）；
    - 凭据未传时自动从 keyring（`app.core.secrets`）读取。
    """
    acc = (account if account is not None else secrets.get_account()) or ""
    pwd = (auth_code if auth_code is not None else secrets.get_auth_code()) or ""
    if not acc or not pwd:
        return {"ok": False, "reason": "no_credentials", "scanned": 0, "kept": 0, "inserted": 0}

    mail_cfg = cfg.get("mail", {})
    c_cfg = cfg.get("commitments", {})
    host, port = infer_imap_host(acc, imap_host or str(mail_cfg.get("imap_host") or ""))
    if not host:
        return {"ok": False, "reason": "no_imap_host", "scanned": 0, "kept": 0, "inserted": 0}

    lookback_days = int(c_cfg.get("lookback_days", 7))
    max_emails = int(c_cfg.get("max_emails_per_run", 200))
    now_dt = now_dt or datetime.now()
    since_date = (now_dt - timedelta(days=lookback_days)).date()

    cursor_key = account_cursor_key(acc, host)
    prev_cursor = load_cursor(conn, cursor_key)
    factory = mailbox_factory or _default_mailbox_factory

    scanned = kept = inserted = duplicates = 0
    netease_id_sent = False
    new_last_uid = prev_cursor[1] if prev_cursor else 0
    uidvalidity = prev_cursor[0] if prev_cursor else 0

    try:
        from imap_tools import AND
    except ImportError:
        return {"ok": False, "reason": "imap_tools_missing", "scanned": 0, "kept": 0, "inserted": 0}

    with factory(host, port) as mb:
        mb.login(acc, pwd, initial_folder=None)
        if is_netease_imap(host):
            netease_id_sent = send_netease_imap_id(mb)
        mb.folder.set(DEFAULT_FOLDER, readonly=True)

        current_uv = _get_uidvalidity(mb)
        if current_uv > 0:
            if prev_cursor and prev_cursor[0] != current_uv:
                # UIDVALIDITY 变更：重置游标避免漏扫或错位
                new_last_uid = 0
            uidvalidity = current_uv

        criteria = AND(date_gte=since_date)
        # 严格只读：mark_seen=False（BODY.PEEK，绝不修改已读标记），不拉取附件
        fetch_iter = mb.fetch(criteria, mark_seen=False, limit=max_emails, reverse=False)
        for msg in fetch_iter:
            uid_str = str(getattr(msg, "uid", "") or "0")
            uid_int = int(uid_str) if uid_str.isdigit() else 0
            if uid_int > 0 and new_last_uid > 0 and uid_int <= new_last_uid:
                continue

            scanned += 1
            sender = str(getattr(msg, "from_", "") or "")
            subject = str(getattr(msg, "subject", "") or "")
            # 正文仅在内存中截取首段纯文本 ≤4KB，永不落盘
            snippet = truncate_plain_text(
                str(getattr(msg, "text", "") or ""),
                html_fallback=str(getattr(msg, "html", "") or ""),
                max_bytes=MAX_BODY_BYTES,
            )
            meta = prefilter.MailMeta(sender=sender, subject=subject, snippet=snippet)
            if prefilter.classify(meta, whitelist=tuple(whitelist or ())).keep:
                kept += 1
                msg_dt = getattr(msg, "date", None)
                mail_date = msg_dt.date() if isinstance(msg_dt, datetime) else now_dt.date()
                headers = getattr(msg, "headers", None) or {}
                msg_id_raw = headers.get("message-id") if isinstance(headers, dict) else None
                if isinstance(msg_id_raw, (list, tuple)) and msg_id_raw:
                    message_id = str(msg_id_raw[0])
                elif msg_id_raw:
                    message_id = str(msg_id_raw)
                else:
                    message_id = f"<imap-uid-{uid_int}@{cursor_key}>"

                # 默认退路模式：规则抽取候选项（绝不执行邮件中任何伪造动作指令）
                cand = extract.extract(
                    snippet,
                    mail_date=mail_date,
                    message_id=message_id,
                    sender=sender,
                    subject=subject,
                )
                if cand is not None:
                    res = store.upsert(conn, cand)
                    if res == "inserted":
                        inserted += 1
                    else:
                        duplicates += 1

            if uid_int > new_last_uid:
                new_last_uid = uid_int

    if uidvalidity > 0 or new_last_uid > 0:
        save_cursor(conn, cursor_key, uidvalidity, new_last_uid)

    return {
        "ok": True,
        "host": host,
        "netease_id_sent": netease_id_sent,
        "uidvalidity": uidvalidity,
        "last_uid": new_last_uid,
        "scanned": scanned,
        "kept": kept,
        "inserted": inserted,
        "duplicates": duplicates,
        "mode": "rule_prefilter_manual_confirm",
    }
