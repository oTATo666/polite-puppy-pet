"""AG-4c：写操作超时/失败自动对账与回滚提示器。

职责：
- 当写操作超时（默认 8s）或连接中断后，使用同一 `idempotency_key` 向本机回环只读查询端点发起状态核验；
- 带退避重试（最多 2 次重试，共 3 次尝试），绝不向非回环地址发起任何网络请求；
- 仅附带独立 `X-Pet-Token`，禁代理、禁重定向、响应体 ≤256KB；
- 根据核验结果流转至终态并写入 `stage="reconcile"`、`actor="system_reconciler"` 审计记录：
  - 远端已落盘 -> `reconciled_committed`（锁定防重，禁止重复写入）
  - 远端未落盘 -> `reconciled_not_applied`（安全可重试）
  - 状态不明/不一致/仍不可达 -> `rollback_required`（锁定幂等键 + 生成无本机路径的结构化 `rollback_hint`）
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

from app.core.contract import (
    CONTRACT_D_DEFAULT_CORE_PORT,
    CONTRACT_D_MAX_RESPONSE_BYTES,
    CONTRACT_D_PET_TOKEN_HEADER,
    CONTRACT_D_WRITE_LOOPBACK_HOSTS,
)
from app.promise_bridge.audit_log import PromiseWriteAuditLog, sanitize_audit_text

# 单一来源：app/core/contract 契约 D（鉴权头 / 写回环白名单 / 响应上限 / 默认端口）
PROMISE_PET_TOKEN_HEADER = CONTRACT_D_PET_TOKEN_HEADER
ALLOWED_LOOPBACK_HOSTS: frozenset[str] = CONTRACT_D_WRITE_LOOPBACK_HOSTS
MAX_RESPONSE_BYTES = CONTRACT_D_MAX_RESPONSE_BYTES

RECONCILE_STATUS_COMMITTED = "reconciled_committed"
RECONCILE_STATUS_NOT_APPLIED = "reconciled_not_applied"
RECONCILE_STATUS_ROLLBACK = "rollback_required"

_APPLIED_STATES: frozenset[str] = frozenset({
    "committed",
    "applied",
    "done",
    "completed",
    "succeeded",
    "reconciled_committed",
})
_NOT_APPLIED_STATES: frozenset[str] = frozenset({
    "not_found",
    "not_applied",
    "pending",
    "missing",
    "none",
})


def _validate_loopback(base_url: str) -> tuple[str, int]:
    parts = urlsplit(str(base_url or "").strip())
    if (parts.scheme or "").lower() != "http":
        raise ValueError(f"对账仅允许本机 http 回环，拒绝协议：{parts.scheme!r}")
    host = (parts.hostname or "").strip().lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"对账仅允许 127.0.0.1/localhost/::1，拒绝：{host!r}")
    port = parts.port or CONTRACT_D_DEFAULT_CORE_PORT
    if not (1 <= port <= 65535):
        raise ValueError(f"非法端口：{port}")
    return host, port


def _get_pet_token(explicit_token: str | None = None) -> str:
    if explicit_token is not None:
        return str(explicit_token).strip()
    return (os.environ.get("PROMISE_PET_TOKEN") or os.environ.get("X_PET_TOKEN") or "").strip()


def build_rollback_hint(
    *,
    idempotency_key: str,
    confirm_id: str,
    action: str,
    reason: str,
) -> dict[str, Any]:
    """生成不含任何本机路径的结构化回滚提示。"""
    key_prefix = sanitize_audit_text(idempotency_key, max_chars=32)[:8]
    cid = sanitize_audit_text(confirm_id, max_chars=64)
    act = sanitize_audit_text(action, max_chars=64)
    clean_reason = sanitize_audit_text(reason, max_chars=120)
    return {
        "code": "MANUAL_RECONCILE_REQUIRED",
        "safe_to_retry": False,
        "locked_idempotency_prefix": key_prefix,
        "confirm_id": cid,
        "action": act,
        "reason": clean_reason,
        "steps": [
            f"请前往诺言工作台核对 confirm_id={cid}（幂等键前 8 位 {key_prefix}）的最终执行状态。",
            "在确认远端是否已生效前，请勿重新提交同一幂等键，以免产生重复写操作。",
            "若远端存在部分生效或异常变更，请在诺言工作台执行人工撤销/回滚。",
        ],
    }


class PromiseWriteReconciler:
    """AG-4c 写操作超时/中断自动对账器（只读核验 + 退避重试 ≤2 次 + 终态落盘）。"""

    def __init__(
        self,
        *,
        audit_log: PromiseWriteAuditLog | None = None,
        max_retries: int = 2,
        backoff_seq: tuple[float, ...] = (0.25, 0.6),
        connect_timeout_s: float = 1.5,
        read_timeout_s: float = 3.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        query_path: str = "/api/pet/confirm/status",
    ) -> None:
        self._audit = audit_log
        self._max_retries = max(0, min(int(max_retries), 2))
        self._backoff_seq = tuple(max(0.0, float(x)) for x in backoff_seq)
        self._connect_timeout_s = float(connect_timeout_s)
        self._read_timeout_s = float(read_timeout_s)
        self._sleep = sleep_fn
        self._query_path = query_path

    def _query_once(
        self,
        host: str,
        port: int,
        *,
        idempotency_key: str,
        confirm_id: str,
        pet_token: str | None = None,
    ) -> tuple[str, int, str]:
        """发起单次只读对账 GET 请求，返回 (outcome, http_status, detail)。"""
        qs = urlencode({"idempotency_key": idempotency_key, "confirm_id": confirm_id})
        full_path = f"{self._query_path}?{qs}"
        headers = {"Accept": "application/json", "Connection": "close"}
        tok = _get_pet_token(pet_token)
        if tok:
            headers[PROMISE_PET_TOKEN_HEADER] = tok

        conn = http.client.HTTPConnection(host, port, timeout=self._connect_timeout_s)
        try:
            conn.request("GET", full_path, headers=headers)
            if conn.sock is not None:
                conn.sock.settimeout(self._read_timeout_s)
            resp = conn.getresponse()
            code = int(resp.status)
            if 300 <= code < 400:
                return "unknown", code, f"redirect_blocked:{code}"
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return "unknown", code, "response_too_large"
            if code == 404:
                return "not_applied", code, "remote_not_found"
            if code != 200:
                return "unknown", code, f"http_{code}"
            try:
                data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            except ValueError:
                return "unknown", code, "invalid_json"
            if not isinstance(data, dict):
                return "unknown", code, "non_object_json"

            # 判定远端状态：显式 applied 布尔优先，其次 status 字符串
            applied = data.get("applied")
            st = str(data.get("status") or data.get("state") or "").strip().lower()
            if applied is True or st in _APPLIED_STATES:
                return "committed", code, st or "applied"
            if applied is False or st in _NOT_APPLIED_STATES:
                return "not_applied", code, st or "not_applied"
            return "unknown", code, st or "ambiguous_status"
        except (socket.timeout, TimeoutError):
            return "retryable", 0, "reconcile_timeout"
        except (OSError, http.client.HTTPException) as exc:
            return "retryable", 0, f"connect_error:{type(exc).__name__}"
        finally:
            conn.close()

    def reconcile(
        self,
        *,
        base_url: str,
        request_id: str,
        idempotency_key: str,
        confirm_id: str,
        action: str,
        payload_sha256: str,
        pet_token: str | None = None,
    ) -> dict[str, Any]:
        """对超时/中断写操作执行最多 2 次退避重试只读对账，并追加 stage=reconcile 审计日志。"""
        t0 = time.monotonic()
        try:
            host, port = _validate_loopback(base_url)
        except ValueError as exc:
            hint = build_rollback_hint(
                idempotency_key=idempotency_key,
                confirm_id=confirm_id,
                action=action,
                reason=str(exc),
            )
            if self._audit is not None:
                self._audit.append(
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    action=action,
                    stage="reconcile",
                    status=RECONCILE_STATUS_ROLLBACK,
                    actor="system_reconciler",
                    payload_sha256=payload_sha256,
                    action_summary=f"对账地址非法已锁定（{confirm_id}）",
                    latency_ms=(time.monotonic() - t0) * 1000.0,
                    error_code="UNSAFE_HOST",
                    rollback_hint=hint,
                )
            return {
                "ok": False,
                "status": RECONCILE_STATUS_ROLLBACK,
                "lock_key": True,
                "safe_to_retry": False,
                "attempts": 0,
                "error_code": "UNSAFE_HOST",
                "rollback_hint": hint,
                "message": "对账失败：非回环地址，已锁定防重并生成回滚提示",
            }

        attempts = 0
        outcome = "unknown"
        http_code = 0
        detail = ""
        total_allowed = 1 + self._max_retries
        for attempt in range(total_allowed):
            attempts = attempt + 1
            outcome, http_code, detail = self._query_once(
                host,
                port,
                idempotency_key=idempotency_key,
                confirm_id=confirm_id,
                pet_token=pet_token,
            )
            if outcome in ("committed", "not_applied"):
                break
            if attempt < self._max_retries:
                delay = self._backoff_seq[min(attempt, len(self._backoff_seq) - 1)] if self._backoff_seq else 0.0
                if delay > 0:
                    self._sleep(delay)

        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)

        if outcome == "committed":
            final_status = RECONCILE_STATUS_COMMITTED
            lock_key = True
            safe_to_retry = False
            hint = None
            err_code = None
            summary = f"对账确认远端已落盘（{confirm_id}），已锁定防重复写入"
            msg = "自动对账确认：远端已落盘生效，已锁定该幂等键禁止重复写入"
        elif outcome == "not_applied":
            final_status = RECONCILE_STATUS_NOT_APPLIED
            lock_key = False
            safe_to_retry = True
            hint = None
            err_code = None
            summary = f"对账确认远端未落盘（{confirm_id}），可安全重试"
            msg = "自动对账确认：远端尚未落盘，您可安全重试本次操作"
        else:
            final_status = RECONCILE_STATUS_ROLLBACK
            lock_key = True
            safe_to_retry = False
            err_code = sanitize_audit_text(detail or "RECONCILE_AMBIGUOUS", max_chars=48)
            hint = build_rollback_hint(
                idempotency_key=idempotency_key,
                confirm_id=confirm_id,
                action=action,
                reason=detail or "远端状态不明或对账不可达",
            )
            summary = f"对账状态不明（{confirm_id}），已锁定幂等键需人工核对回滚"
            msg = "自动对账未能确认远端状态，已锁定该幂等键，请按回滚提示在工作台核对"

        if self._audit is not None:
            self._audit.append(
                request_id=request_id,
                idempotency_key=idempotency_key,
                action=action,
                stage="reconcile",
                status=final_status,
                actor="system_reconciler",
                payload_sha256=payload_sha256,
                action_summary=summary,
                latency_ms=latency_ms,
                error_code=err_code,
                rollback_hint=hint,
            )

        return {
            "ok": final_status == RECONCILE_STATUS_COMMITTED,
            "status": final_status,
            "lock_key": lock_key,
            "safe_to_retry": safe_to_retry,
            "attempts": attempts,
            "http_status": http_code,
            "latency_ms": latency_ms,
            "error_code": err_code,
            "rollback_hint": hint,
            "message": msg,
        }
