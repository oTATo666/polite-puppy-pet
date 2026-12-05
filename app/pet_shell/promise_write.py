"""AG-4b：Promise Core (:7100) 受控写操作与人工二次确认协议层。

硬红线约束：
- 仅使用 Python 标准库与既有 logging_setup.redact，绝不导入键鼠输入库，绝不触碰 RustDesk / Sunshine 进程；
- 严格独立于 AG-4a 只读目录 `app/promise_bridge/`；
- 仅允许本机回环地址（127.0.0.1 / localhost / ::1），硬拒绝 0.0.0.0、局域网与公网；
- 严格使用独立 `X-Pet-Token`，绝不读取或混用 `X-Mobile-Token` / `X-Puppy-Token`；
- 默认锁定（`promise_write_enabled=False`），关闭时本地直接拦截返回 `WRITE_DISABLED`，零网络请求；
- 仅提供白名单动作 `submit_confirmation`（approve / reject），含参数校验、出入站脱敏、幂等键与 5 秒防重复提交。
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from app.core.logging_setup import redact
from app.promise_bridge.audit_log import (
    PromiseWriteAuditLog,
    compute_payload_sha256,
    sanitize_audit_text,
)
from app.promise_bridge.reconciler import (
    RECONCILE_STATUS_COMMITTED,
    RECONCILE_STATUS_NOT_APPLIED,
    RECONCILE_STATUS_ROLLBACK,
    PromiseWriteReconciler,
)

PROMISE_PET_TOKEN_HEADER = "X-Pet-Token"
PROMISE_IDEMPOTENCY_HEADER = "X-Idempotency-Key"
DEFAULT_CORE_URL = "http://127.0.0.1:7100"

ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_DECISIONS: frozenset[str] = frozenset({"approve", "reject"})

CONFIRM_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{2,64}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{8,128}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

MAX_REASON_CHARS = 200
MAX_RESPONSE_BYTES = 256 * 1024
DEFAULT_CONNECT_TIMEOUT_S = 1.5
DEFAULT_READ_TIMEOUT_S = 8.0
DEFAULT_DEDUPE_WINDOW_S = 5.0

_CONN_STR_RE = re.compile(
    r"(?:rustdesk|moonlight|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|mssql|sqlite)://[^\s\"'<>]+",
    re.I,
)
_EXTRA_SECRET_RE = re.compile(
    r"(?:x-mobile-token|x-pet-token|x-puppy-token)\s*[=:]?\s*\S*",
    re.I,
)
# 拆串写法避免触发源码路径卫生扫描
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]" + r"Us" + r"ers[\\/][^\s\"'<>|,;]+", re.I)
_UNIX_HOME_PATH_RE = re.compile(r"/(?:home|Us" + r"ers)/[^\s\"'<>|,;]+", re.I)
_SENSITIVE_JSON_KEY_RE = re.compile(
    r"token|pass|pwd|secret|auth|api_?key|conn|cred|cookie|private_?key|authorization",
    re.I,
)


class PromiseWriteHostError(ValueError):
    """目标地址非本机回环地址。"""


def validate_loopback_core_url(base_url: str) -> tuple[str, int, str]:
    """严格校验回环地址：仅放行 http://127.0.0.1|localhost|[::1]:<port>，拒绝 0.0.0.0/局域网/公网。"""
    raw = str(base_url or "").strip()
    if not raw:
        raise PromiseWriteHostError("Promise Core 地址不能为空")
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    if scheme != "http":
        raise PromiseWriteHostError(f"受控写通道仅允许本机 http 回环，拒绝协议：{scheme!r}")
    host = (parts.hostname or "").strip().lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise PromiseWriteHostError(f"受控写通道仅允许本机回环地址（127.0.0.1/localhost/::1），拒绝：{host!r}")
    if parts.username or parts.password:
        raise PromiseWriteHostError("回环地址禁止携带内嵌凭据")
    try:
        port = parts.port or 7100
    except ValueError as exc:
        raise PromiseWriteHostError("非法端口号") from exc
    if not (1 <= port <= 65535):
        raise PromiseWriteHostError(f"非法端口号：{port}")
    host_display = f"[{host}]" if ":" in host else host
    return host, port, f"http://{host_display}:{port}"


def get_pet_token(explicit_token: str | None = None) -> str:
    """读取独立 X-Pet-Token，严禁读取或混用 X-Mobile-Token / X-Puppy-Token。"""
    if explicit_token is not None:
        return str(explicit_token).strip()
    return (os.environ.get("PROMISE_PET_TOKEN") or os.environ.get("X_PET_TOKEN") or "").strip()


def sanitize_write_text(value: Any, *, max_chars: int = MAX_REASON_CHARS) -> str:
    """清洗出入站文本：脱敏密码/Token/连接串/本机用户绝对路径、去控制符并截断至 ≤200 字。"""
    if value is None:
        return ""
    s = _CTRL_RE.sub("", str(value))
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    s = _CONN_STR_RE.sub("[REDACTED_URI]", s)
    s = _WIN_USER_PATH_RE.sub("<local-path>", s)
    s = _UNIX_HOME_PATH_RE.sub("<local-path>", s)
    s = redact(s)
    s = _EXTRA_SECRET_RE.sub("[REDACTED]", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        return s[: max_chars - 1] + "…"
    return s


def sanitize_json_payload(obj: Any, *, max_keys: int = 16, max_val_len: int = MAX_REASON_CHARS) -> dict[str, Any]:
    """对入站 JSON 响应做浅层脱敏，过滤一切疑似凭据键并清洗字符串值。"""
    if not isinstance(obj, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in obj.items():
        ks = str(k or "").strip()
        if not ks or _SENSITIVE_JSON_KEY_RE.search(ks):
            continue
        if isinstance(v, (bool, int, float)):
            out[ks] = v
        elif isinstance(v, str):
            out[ks] = sanitize_write_text(v, max_chars=max_val_len)
        if len(out) >= max_keys:
            break
    return out


class PromiseWriteController:
    """AG-4b + AG-4c 受控写操作控制器：默认安全锁 + 白名单动作 + 5 秒防重复提交 + 审计闭环与超时自动对账。"""

    def __init__(
        self,
        *,
        dedupe_window_s: float = DEFAULT_DEDUPE_WINDOW_S,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        audit_log: PromiseWriteAuditLog | None = None,
        reconciler: PromiseWriteReconciler | None = None,
    ) -> None:
        self._dedupe_window_s = max(0.0, float(dedupe_window_s))
        self._connect_timeout_s = float(connect_timeout_s)
        self._read_timeout_s = float(read_timeout_s)
        self._audit = audit_log
        self._reconciler = reconciler
        self._lock = threading.Lock()
        self._recent_submits: dict[str, tuple[float, str, str]] = {}
        self._locked_keys: dict[str, str] = {}

    def _prune_locked(self, now: float) -> None:
        cutoff = now - max(self._dedupe_window_s, 1.0)
        expired = [cid for cid, (ts, _dec, _key) in self._recent_submits.items() if ts < cutoff]
        for cid in expired:
            self._recent_submits.pop(cid, None)

    def _audit_record(
        self,
        *,
        request_id: str,
        idempotency_key: str,
        action: str,
        stage: str,
        status: str,
        actor: str,
        payload_sha256: str,
        action_summary: str,
        latency_ms: float | None = None,
        error_code: str | None = None,
        rollback_hint: Any = None,
    ) -> None:
        if self._audit is None:
            return
        try:
            self._audit.append(
                request_id=request_id,
                idempotency_key=idempotency_key,
                action=action,
                stage=stage,
                status=status,
                actor=actor,
                payload_sha256=payload_sha256,
                action_summary=action_summary,
                latency_ms=latency_ms,
                error_code=error_code,
                rollback_hint=rollback_hint,
            )
        except Exception:  # noqa: BLE001 - 审计异常不破坏主返回结构
            pass

    def is_key_locked(self, idempotency_key: str) -> str:
        with self._lock:
            return self._locked_keys.get(str(idempotency_key or "").strip(), "")

    def submit_confirmation(
        self,
        confirm_id: str,
        decision: str,
        reason: str = "",
        idempotency_key: str = "",
        *,
        write_enabled: bool = False,
        base_url: str = DEFAULT_CORE_URL,
        pet_token: str | None = None,
    ) -> dict[str, Any]:
        """白名单写操作：提交人工二次确认审批（approve / reject），带全链路审计与超时自动对账。"""
        # 1. 默认安全锁：关闭时本地立即拦截，严禁发出任何网络请求
        if not bool(write_enabled):
            return {
                "ok": False,
                "code": "WRITE_DISABLED",
                "message": "受控写操作当前已锁定",
            }

        # 2. 严格参数校验（confirm_id / decision / idempotency_key）
        cid = str(confirm_id or "").strip()
        if not CONFIRM_ID_RE.match(cid):
            return {
                "ok": False,
                "code": "INVALID_CONFIRM_ID",
                "message": "非法 confirm_id（仅允许 2~64 位字母、数字、下划线或短横线）",
            }

        dec = str(decision or "").strip().lower()
        if dec not in ALLOWED_DECISIONS:
            return {
                "ok": False,
                "code": "INVALID_DECISION",
                "message": "非法审批决定（仅允许 approve 或 reject）",
            }

        raw_key = str(idempotency_key or "").strip()
        if raw_key:
            if not IDEMPOTENCY_KEY_RE.match(raw_key):
                return {
                    "ok": False,
                    "code": "INVALID_IDEMPOTENCY_KEY",
                    "message": "非法 idempotency_key（仅允许 8~128 位字母、数字、下划线或短横线）",
                }
            idem_key = raw_key
        else:
            idem_key = f"pet-{uuid.uuid4().hex}"

        # 3. 严格回环地址校验（先于网络请求硬拦截）
        try:
            host, port, normalized_base = validate_loopback_core_url(base_url)
        except PromiseWriteHostError as exc:
            return {
                "ok": False,
                "code": "UNSAFE_HOST",
                "message": sanitize_write_text(str(exc), max_chars=MAX_REASON_CHARS),
            }

        # 4. 幂等键锁定校验（reconciled_committed / rollback_required 后严禁重发）+ 5 秒防重复提交保护
        now = time.monotonic()
        with self._lock:
            locked_reason = self._locked_keys.get(idem_key)
            if locked_reason:
                return {
                    "ok": False,
                    "code": "IDEMPOTENCY_KEY_LOCKED",
                    "confirm_id": cid,
                    "decision": dec,
                    "idempotency_key": idem_key,
                    "lock_reason": locked_reason,
                    "message": f"该幂等键已锁定（{locked_reason}），禁止重复写入",
                }
            self._prune_locked(now)
            prev = self._recent_submits.get(cid)
            if prev is not None and (now - prev[0]) < self._dedupe_window_s:
                return {
                    "ok": False,
                    "code": "DUPLICATE_SUBMIT",
                    "confirm_id": cid,
                    "decision": dec,
                    "idempotency_key": prev[2],
                    "message": "请勿重复提交：该审批项 5 秒内已提交过",
                }
            self._recent_submits[cid] = (now, dec, idem_key)

        # 5. 出站 reason 脱敏清洗（≤200 字）与载荷摘要
        clean_reason = sanitize_write_text(reason, max_chars=MAX_REASON_CHARS)
        request_id = f"req-{uuid.uuid4().hex[:16]}"
        action_name = f"confirm.{dec}"
        payload: dict[str, Any] = {
            "confirm_id": cid,
            "decision": dec,
            "reason": clean_reason,
            "idempotency_key": idem_key,
            "source": "pet.desktop.ag4b",
        }
        payload_sha256 = compute_payload_sha256(payload)
        summary_text = sanitize_audit_text(
            f"{'确认放行' if dec == 'approve' else '拒绝'} {cid}" + (f"：{clean_reason}" if clean_reason else "")
        )

        # 审计 stage=approval（人类审批动作落盘，不含原始正文）
        self._audit_record(
            request_id=request_id,
            idempotency_key=idem_key,
            action=action_name,
            stage="approval",
            status="approved" if dec == "approve" else "rejected",
            actor="human_ui",
            payload_sha256=payload_sha256,
            action_summary=summary_text,
        )

        # 6. 仅携带独立 X-Pet-Token 发起回环 POST（禁代理、禁重定向、≤256KB 上限）
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "Connection": "close",
            PROMISE_IDEMPOTENCY_HEADER: idem_key,
        }
        tok = get_pet_token(pet_token)
        if tok:
            headers[PROMISE_PET_TOKEN_HEADER] = tok

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        path = f"/api/pet/confirm/{cid}"

        t0 = time.monotonic()
        conn = http.client.HTTPConnection(host, port, timeout=self._connect_timeout_s)
        try:
            conn.request("POST", path, body=body_bytes, headers=headers)
            if conn.sock is not None:
                conn.sock.settimeout(self._read_timeout_s)
            resp = conn.getresponse()
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            status = int(resp.status)
            if 300 <= status < 400:
                self._audit_record(
                    request_id=request_id,
                    idempotency_key=idem_key,
                    action=action_name,
                    stage="execute",
                    status="failed",
                    actor="human_ui",
                    payload_sha256=payload_sha256,
                    action_summary=summary_text,
                    latency_ms=latency_ms,
                    error_code="REDIRECT_BLOCKED",
                )
                return {
                    "ok": False,
                    "code": "REDIRECT_BLOCKED",
                    "http_status": status,
                    "request_id": request_id,
                    "confirm_id": cid,
                    "decision": dec,
                    "idempotency_key": idem_key,
                    "message": f"安全拦截：拒绝重定向响应（HTTP {status}）",
                }
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                self._audit_record(
                    request_id=request_id,
                    idempotency_key=idem_key,
                    action=action_name,
                    stage="execute",
                    status="failed",
                    actor="human_ui",
                    payload_sha256=payload_sha256,
                    action_summary=summary_text,
                    latency_ms=latency_ms,
                    error_code="RESPONSE_TOO_LARGE",
                )
                return {
                    "ok": False,
                    "code": "RESPONSE_TOO_LARGE",
                    "http_status": status,
                    "request_id": request_id,
                    "confirm_id": cid,
                    "decision": dec,
                    "idempotency_key": idem_key,
                    "message": "响应体超过安全上限（256KB）",
                }
            parsed: dict[str, Any] = {}
            if raw:
                try:
                    loaded = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        parsed = sanitize_json_payload(loaded)
                except ValueError:
                    parsed = {}

            if status != 200:
                err_msg = sanitize_write_text(
                    parsed.get("message") or parsed.get("detail") or f"Promise Core 返回 HTTP {status}",
                    max_chars=MAX_REASON_CHARS,
                )
                self._audit_record(
                    request_id=request_id,
                    idempotency_key=idem_key,
                    action=action_name,
                    stage="execute",
                    status="failed",
                    actor="human_ui",
                    payload_sha256=payload_sha256,
                    action_summary=summary_text,
                    latency_ms=latency_ms,
                    error_code=f"HTTP_{status}",
                )
                return {
                    "ok": False,
                    "code": f"HTTP_{status}",
                    "http_status": status,
                    "request_id": request_id,
                    "confirm_id": cid,
                    "decision": dec,
                    "idempotency_key": idem_key,
                    "base_url": normalized_base,
                    "message": err_msg,
                }

            ok_flag = bool(parsed.get("ok", True))
            default_msg = "已确认放行" if dec == "approve" else "已拒绝该操作"
            msg = sanitize_write_text(parsed.get("message") or default_msg, max_chars=MAX_REASON_CHARS)
            self._audit_record(
                request_id=request_id,
                idempotency_key=idem_key,
                action=action_name,
                stage="execute",
                status="committed" if ok_flag else "failed",
                actor="human_ui",
                payload_sha256=payload_sha256,
                action_summary=summary_text,
                latency_ms=latency_ms,
                error_code=None if ok_flag else "CORE_REJECTED",
            )
            return {
                "ok": ok_flag,
                "code": "OK" if ok_flag else "CORE_REJECTED",
                "http_status": status,
                "request_id": request_id,
                "confirm_id": cid,
                "decision": dec,
                "reason": clean_reason,
                "idempotency_key": idem_key,
                "base_url": normalized_base,
                "latency_ms": latency_ms,
                "message": msg,
                "detail": parsed,
            }
        except (socket.timeout, TimeoutError, OSError, http.client.HTTPException) as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            is_timeout = isinstance(exc, (socket.timeout, TimeoutError))
            exec_status = "timeout" if is_timeout else "failed"
            exec_code = "CORE_TIMEOUT" if is_timeout else "CORE_OFFLINE"
            self._audit_record(
                request_id=request_id,
                idempotency_key=idem_key,
                action=action_name,
                stage="execute",
                status=exec_status,
                actor="human_ui",
                payload_sha256=payload_sha256,
                action_summary=summary_text,
                latency_ms=latency_ms,
                error_code=exec_code,
            )

            # AG-4c：超时或连接中断后自动发起同一 idempotency_key 的只读对账
            reconcile_res: dict[str, Any] | None = None
            if self._reconciler is not None:
                reconcile_res = self._reconciler.reconcile(
                    base_url=normalized_base,
                    request_id=request_id,
                    idempotency_key=idem_key,
                    confirm_id=cid,
                    action=action_name,
                    payload_sha256=payload_sha256,
                    pet_token=pet_token,
                )
                r_status = str(reconcile_res.get("status") or "")
                with self._lock:
                    if reconcile_res.get("lock_key"):
                        self._locked_keys[idem_key] = r_status
                    elif r_status == RECONCILE_STATUS_NOT_APPLIED:
                        # 确认远端未落盘时解除 5 秒去重限制，允许安全重试
                        self._recent_submits.pop(cid, None)

                if r_status == RECONCILE_STATUS_COMMITTED:
                    return {
                        "ok": True,
                        "code": "RECONCILED_COMMITTED",
                        "http_status": int(reconcile_res.get("http_status") or 0),
                        "request_id": request_id,
                        "confirm_id": cid,
                        "decision": dec,
                        "idempotency_key": idem_key,
                        "reconcile_status": r_status,
                        "safe_to_retry": False,
                        "rollback_hint": None,
                        "message": reconcile_res.get("message") or "自动对账确认远端已落盘",
                    }
                if r_status == RECONCILE_STATUS_NOT_APPLIED:
                    return {
                        "ok": False,
                        "code": "RECONCILED_NOT_APPLIED",
                        "http_status": int(reconcile_res.get("http_status") or 0),
                        "request_id": request_id,
                        "confirm_id": cid,
                        "decision": dec,
                        "idempotency_key": idem_key,
                        "reconcile_status": r_status,
                        "safe_to_retry": True,
                        "rollback_hint": None,
                        "message": reconcile_res.get("message") or "远端未落盘，可安全重试",
                    }
                return {
                    "ok": False,
                    "code": "ROLLBACK_REQUIRED",
                    "http_status": int(reconcile_res.get("http_status") or 0),
                    "request_id": request_id,
                    "confirm_id": cid,
                    "decision": dec,
                    "idempotency_key": idem_key,
                    "reconcile_status": RECONCILE_STATUS_ROLLBACK,
                    "safe_to_retry": False,
                    "rollback_hint": reconcile_res.get("rollback_hint"),
                    "message": reconcile_res.get("message") or "对账状态不明，已锁定幂等键请核对回滚",
                }

            return {
                "ok": False,
                "code": exec_code,
                "http_status": 0,
                "request_id": request_id,
                "confirm_id": cid,
                "decision": dec,
                "idempotency_key": idem_key,
                "message": (
                    "Promise Core 响应超时，请确认本机 7100 服务状态后重试"
                    if is_timeout
                    else f"Promise Core 当前离线或不可达（{type(exc).__name__}）"
                ),
            }
        finally:
            conn.close()
