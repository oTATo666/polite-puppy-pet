"""诺言只读协同契约：路由白名单、Snapshot 规范模型、清洗截断与外链白名单校验。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.core.contract import (
    CONTRACT_D_MAX_LIST_ITEMS,
    CONTRACT_D_MAX_RESPONSE_BYTES,
    CONTRACT_D_MAX_TEXT_CHARS,
    CONTRACT_D_READONLY_LOOPBACK_HOSTS,
    CONTRACT_D_READONLY_PATHS,
    contract_strip_control_chars,
)

# 单一来源：app/core/contract 契约 D（只读回环白名单 / 只读路由白名单 / 清洗上限）
MAX_TEXT_CHARS = CONTRACT_D_MAX_TEXT_CHARS
MAX_LIST_ITEMS = CONTRACT_D_MAX_LIST_ITEMS
MAX_RESPONSE_BYTES = CONTRACT_D_MAX_RESPONSE_BYTES  # 256 KB 硬上限

ALLOWED_LOOPBACK_HOSTS: frozenset[str] = CONTRACT_D_READONLY_LOOPBACK_HOSTS
ALLOWED_READONLY_PATHS: frozenset[str] = CONTRACT_D_READONLY_PATHS


class RouteNotAllowedError(ValueError):
    """请求路径不在 AG-4a 只读白名单内。"""


class UnsafeHostError(ValueError):
    """目标主机不是受允许的本机回环地址。"""


class UnsafeExternalUrlError(ValueError):
    """外链协议或主机不在安全白名单内。"""


def validate_readonly_path(path: str) -> str:
    """严格校验请求路径：剥离查询串前先校验基础路径必须在只读白名单内。"""
    if not isinstance(path, str) or not path.startswith("/"):
        raise RouteNotAllowedError(f"非法路径：{path!r}")
    base_path = path.split("?", 1)[0].split("#", 1)[0]
    if ".." in base_path or "//" in base_path:
        raise RouteNotAllowedError(f"禁止路径穿越：{base_path!r}")
    if base_path not in ALLOWED_READONLY_PATHS:
        raise RouteNotAllowedError(f"路径不在只读白名单内：{base_path!r}")
    return base_path


def validate_loopback_base_url(base_url: str) -> tuple[str, int]:
    """仅放行 http://127.0.0.1:<port> 或 http://localhost:<port>。"""
    if not isinstance(base_url, str) or not base_url.strip():
        raise UnsafeHostError("base_url 不能为空")
    parts = urlsplit(base_url.strip())
    if parts.scheme != "http":
        raise UnsafeHostError(f"回环桥仅允许 http 协议，拒绝：{parts.scheme!r}")
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise UnsafeHostError(f"回环桥仅允许 127.0.0.1/localhost，拒绝：{host!r}")
    port = parts.port or 7100
    if not (1 <= port <= 65535):
        raise UnsafeHostError(f"非法端口：{port}")
    return host, port


def validate_external_url(url: str) -> str:
    """外链白名单校验：仅放行 https://（任意合法域名）与 http://127.0.0.1（本机）。

    严格拒绝 http://非本机、file:、javascript:、cmd:、data: 等协议。
    """
    if not isinstance(url, str) or not url.strip():
        raise UnsafeExternalUrlError("外链不能为空")
    raw = url.strip()
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "https":
        if not host:
            raise UnsafeExternalUrlError(f"https 链接缺少主机名：{raw!r}")
        return raw
    if scheme == "http" and host == "127.0.0.1":
        return raw
    raise UnsafeExternalUrlError(f"拒绝非白名单外链协议或主机：{raw!r}")


def clean_text(value: Any, *, max_chars: int = MAX_TEXT_CHARS) -> str:
    """清洗控制字符并截断至 ≤200 字，防止恶意超长或控制符注入。"""
    if value is None:
        return ""
    s = contract_strip_control_chars(value).strip()
    if len(s) > max_chars:
        return s[: max_chars - 1] + "…"
    return s


def clamp_list(items: Any, *, max_items: int = MAX_LIST_ITEMS) -> list[Any]:
    if not isinstance(items, list):
        return []
    return items[:max_items]


@dataclass(frozen=True)
class ApprovalCard:
    confirm_id: str
    action: str
    target_display: str
    risk_label: str
    summary_sha256_8: str = ""
    expires_at: str = ""
    status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirm_id": self.confirm_id,
            "action": self.action,
            "target_display": self.target_display,
            "risk_label": self.risk_label,
            "summary_sha256_8": self.summary_sha256_8,
            "expires_at": self.expires_at,
            "status": self.status,
        }


@dataclass(frozen=True)
class QuotaInfo:
    pill_summary: str = "未知"
    pill_severity: str = "unknown"
    has_estimated: bool = False
    total_tokens_today: int = 0
    total_cost_usd_today: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pill_summary": self.pill_summary,
            "pill_severity": self.pill_severity,
            "has_estimated": self.has_estimated,
            "total_tokens_today": self.total_tokens_today,
            "total_cost_usd_today": self.total_cost_usd_today,
        }


@dataclass(frozen=True)
class TaskItem:
    task_id: str
    title: str
    status: str
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "status": self.status,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class Snapshot:
    online: bool = False
    protocol_version: str = "VERSION_UNKNOWN"
    fetched_at: str = ""
    pending_cards: tuple[ApprovalCard, ...] = ()
    quota: QuotaInfo = field(default_factory=QuotaInfo)
    active_tasks: tuple[TaskItem, ...] = ()
    recent_tasks: tuple[TaskItem, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def has_activity(self) -> bool:
        return bool(self.pending_cards or self.active_tasks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "online": self.online,
            "protocol_version": self.protocol_version,
            "fetched_at": self.fetched_at,
            "pending_count": len(self.pending_cards),
            "pending_cards": [c.to_dict() for c in self.pending_cards],
            "quota": self.quota.to_dict(),
            "active_count": len(self.active_tasks),
            "active_tasks": [t.to_dict() for t in self.active_tasks],
            "recent_count": len(self.recent_tasks),
            "recent_tasks": [t.to_dict() for t in self.recent_tasks],
            "warnings": list(self.warnings),
        }
