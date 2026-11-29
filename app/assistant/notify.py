"""桌面通知封装（winotify）。未安装或失败时优雅降级，绝不崩溃。"""
from __future__ import annotations

import logging

logger = logging.getLogger("puppy")
APP_ID = "PolitePuppyNext"


def notify(title: str, message: str) -> bool:
    try:
        from winotify import Notification

        toast = Notification(app_id=APP_ID, title=title, msg=message)
        toast.show()
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响主流程
        logger.warning("桌面通知失败（%s），已降级", type(exc).__name__)
        return False