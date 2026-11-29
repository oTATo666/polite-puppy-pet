"""邮件发送：收件人结构性锁死为 keyring SMTP 登录账号本人，强制 TLS，无附件。

函数签名不含任何可指定第三方收件人的参数（收件人恒等于登录账号）。
未启用或无凭据时由调用方降级本地存档 + 桌面通知。
"""
from __future__ import annotations

import logging
import smtplib
from email.mime.text import MIMEText

from app.core import secrets

logger = logging.getLogger("puppy")


class MailError(RuntimeError):
    pass


def send_daily_report(subject: str, html_body: str, cfg: dict) -> dict:
    """把日报 HTML 发给登录账号本人。失败抛 MailError 供调用方进补发队列。"""
    mail_cfg = cfg.get("mail", {})
    account = secrets.get_account()
    auth_code = secrets.get_auth_code()
    if not account or not auth_code:
        raise MailError("no_credentials")

    recipient = account  # 结构性锁死：发给自己，代码层无第三方收件人入口
    host = mail_cfg.get("smtp_host", "")
    port = int(mail_cfg.get("smtp_port", 465))
    use_ssl = bool(mail_cfg.get("smtp_ssl", True))

    msg = MIMEText(html_body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = account
    msg["To"] = recipient

    try:
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.starttls()
        try:
            server.login(account, auth_code)
            server.sendmail(account, [recipient], msg.as_string())
        finally:
            server.quit()
    except (smtplib.SMTPException, OSError) as exc:
        logger.warning("SMTP 发送失败（%s），保留本地存档进补发队列", type(exc).__name__)
        raise MailError(type(exc).__name__) from exc
    return {"sent": True, "recipient": recipient}