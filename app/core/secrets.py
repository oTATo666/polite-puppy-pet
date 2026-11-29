"""凭据托管：keyring 对接 Windows 凭据管理器，读写 PolitePuppyNext/mail 账号与授权码。

任何异常与日志均脱敏，绝不打印明文授权码。收件人恒等于此账号本人（结构性锁死）。
"""
from __future__ import annotations

import logging

SERVICE = "PolitePuppyNext/mail"
_ACCOUNT_KEY = "account"
_AUTH_KEY = "auth_code"

logger = logging.getLogger("puppy")


def get_account() -> str | None:
    try:
        import keyring

        return keyring.get_password(SERVICE, _ACCOUNT_KEY)
    except Exception as exc:  # noqa: BLE001 - 凭据库不可用时优雅降级
        logger.warning("读取 SMTP 账号失败（%s），降级本地通知", type(exc).__name__)
        return None


def get_auth_code() -> str | None:
    try:
        import keyring

        return keyring.get_password(SERVICE, _AUTH_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 SMTP 授权码失败（%s），降级本地通知", type(exc).__name__)
        return None


def set_credentials(account: str, auth_code: str) -> bool:
    try:
        import keyring

        keyring.set_password(SERVICE, _ACCOUNT_KEY, account)
        keyring.set_password(SERVICE, _AUTH_KEY, auth_code)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入凭据失败（%s）", type(exc).__name__)
        return False


def credentials_available() -> bool:
    return bool(get_account() and get_auth_code())