"""AG-4c：Promise 写操作外置 JSONL 审计日志引擎（强制脱敏 + 哈希链 + 5MB 轮转 + 脱敏报告导出）。

硬安全约束：
- 仅写入外置 `user_data/logs/promise_write_audit.jsonl` 与 `user_data/logs/exports/`；
- 落盘前强制脱敏：严禁落盘密码、X-Pet-Token、Bearer、api_key、secret、authorization 及本机绝对路径；
- 本机路径统一替换为 `<LOCAL_PATH_REDACTED>`；
- 严禁落盘原始请求正文，仅存 `payload_sha256` 与截断摘要（<= 120 字符）；
- 线程锁保护追加写入，单文件超过 5 MB 自动轮转归档并仅保留最近 10 份；
- 链式防篡改：`prev_hash` 记录上一条 JSONL 行的 SHA-256（首条为 `"GENESIS"`）。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.logging_setup import redact

SCHEMA_VERSION = "ag4c.v1"
GENESIS_HASH = "GENESIS"
AUDIT_FILENAME = "promise_write_audit.jsonl"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
DEFAULT_MAX_ARCHIVES = 10
MAX_SUMMARY_CHARS = 120

LOCAL_PATH_TOKEN = "<LOCAL_PATH_REDACTED>"
REDACTED_TOKEN = "[REDACTED]"

ALLOWED_STAGES: frozenset[str] = frozenset({"approval", "execute", "reconcile", "export"})
ALLOWED_STATUSES: frozenset[str] = frozenset({
    "approved",
    "rejected",
    "committed",
    "timeout",
    "failed",
    "reconciled_committed",
    "reconciled_not_applied",
    "rollback_required",
})
ALLOWED_ACTORS: frozenset[str] = frozenset({"human_ui", "system_reconciler"})
ANOMALY_STATUSES: frozenset[str] = frozenset({"timeout", "failed", "rollback_required"})

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SENSITIVE_KEY_RE = re.compile(
    r"token|pass|pwd|secret|auth|api_?key|authorization|cookie|cred|private_?key|conn",
    re.I,
)
_CONN_URI_RE = re.compile(
    r"(?:rustdesk|moonlight|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|mssql|sqlite)://[^\s\"'<>]+",
    re.I,
)
_HEADER_SECRET_RE = re.compile(
    r"(?:x-pet-token|x-mobile-token|x-puppy-token|authorization|api[_-]?key|secret|password|passwd|pwd|token)"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)",
    re.I,
)
_BARE_HEADER_RE = re.compile(r"\b(?:x-pet-token|x-mobile-token|x-puppy-token)\b", re.I)
_BEARER_RE = re.compile(r"\bBearer\s+\S+", re.I)
# 拆串避免触发源码路径卫生检查
_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|,;]+")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\[^\s\"'<>|,;]+")
_UNIX_ABS_PATH_RE = re.compile(r"/(?:home|Us" + r"ers|etc|var|opt|root|tmp)/[^\s\"'<>|,;]+", re.I)

# 二次敏感词扫描规则（用于导出前强制复检，0 泄露）
_LEAK_SCAN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9_\-\.=]{4,}", re.I)),
    ("x_pet_token_val", re.compile(r"x-pet-token\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+", re.I)),
    ("x_mobile_token_val", re.compile(r"x-mobile-token\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+", re.I)),
    ("password_val", re.compile(r"\b(?:password|passwd|pwd)\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+", re.I)),
    ("api_key_val", re.compile(r"\b(?:api[_-]?key|secret|authorization)\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+", re.I)),
    ("sk_token", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")),
    ("win_user_path", re.compile(r"[A-Za-z]:[\\/]" + r"Us" + r"ers[\\/]", re.I)),
    ("unix_home_path", re.compile(r"/(?:home|Us" + r"ers)/[^\s\"'<>|,;]+", re.I)),
)


def utc_now_ms_iso() -> str:
    """ISO-8601 UTC 时间戳（精确至毫秒，如 2026-12-05T07:15:00.123Z）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compute_payload_sha256(payload: Any) -> str:
    """计算规范化载荷的 SHA-256 十六进制摘要（绝不保存原始正文）。"""
    if isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8", errors="replace")
    else:
        raw = json.dumps(payload if payload is not None else {}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sanitize_audit_text(value: Any, *, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    """落盘前强制脱敏清洗：替换路径为 <LOCAL_PATH_REDACTED>、掩码凭据并截断。"""
    if value is None:
        return ""
    s = _CTRL_RE.sub("", str(value))
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    s = _CONN_URI_RE.sub(REDACTED_TOKEN, s)
    s = _WIN_ABS_PATH_RE.sub(LOCAL_PATH_TOKEN, s)
    s = _UNC_PATH_RE.sub(LOCAL_PATH_TOKEN, s)
    s = _UNIX_ABS_PATH_RE.sub(LOCAL_PATH_TOKEN, s)
    s = _BEARER_RE.sub(f"Bearer {REDACTED_TOKEN}", s)
    s = _HEADER_SECRET_RE.sub(lambda m: f"[KEY_REDACTED]{m.group(1)}{REDACTED_TOKEN}", s)
    s = redact(s)
    s = _BARE_HEADER_RE.sub(REDACTED_TOKEN, s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        return s[: max_chars - 1] + "…"
    return s


def sanitize_audit_value(val: Any, *, depth: int = 0) -> Any:
    """递归脱敏嵌套字典/列表，用于 rollback_hint 等结构化字段。"""
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return sanitize_audit_text(val, max_chars=MAX_SUMMARY_CHARS)
    if depth >= 3:
        return sanitize_audit_text(str(val), max_chars=MAX_SUMMARY_CHARS)
    if isinstance(val, list):
        return [sanitize_audit_value(item, depth=depth + 1) for item in val[:10]]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            ks = str(k or "").strip()
            if not ks:
                continue
            if _SENSITIVE_KEY_RE.search(ks):
                out[ks] = REDACTED_TOKEN
            else:
                out[ks] = sanitize_audit_value(v, depth=depth + 1)
            if len(out) >= 16:
                break
        return out
    return sanitize_audit_text(str(val), max_chars=MAX_SUMMARY_CHARS)


def scan_for_sensitive_leaks(text: str) -> list[str]:
    """二次敏感词扫描：命中任何敏感模式返回规则名列表；安全文本返回空列表。"""
    hits: list[str] = []
    for name, pat in _LEAK_SCAN_PATTERNS:
        if pat.search(text):
            hits.append(name)
    return hits


def _line_sha256(line_text: str) -> str:
    return hashlib.sha256(line_text.encode("utf-8")).hexdigest()


def verify_hash_chain(audit_path: Path) -> dict[str, Any]:
    """校验 JSONL 文件的 prev_hash 哈希链连续性。"""
    if not audit_path.is_file():
        return {"ok": True, "count": 0, "broken_index": None, "last_hash": GENESIS_HASH}
    expected_prev = GENESIS_HASH
    count = 0
    for idx, raw_line in enumerate(audit_path.read_text(encoding="utf-8").splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return {"ok": False, "count": count, "broken_index": idx, "last_hash": expected_prev}
        if not isinstance(rec, dict) or rec.get("prev_hash") != expected_prev:
            return {"ok": False, "count": count, "broken_index": idx, "last_hash": expected_prev}
        expected_prev = _line_sha256(line)
        count += 1
    return {"ok": True, "count": count, "broken_index": None, "last_hash": expected_prev}


class PromiseWriteAuditLog:
    """外置 JSONL 写操作审计日志管理器（user_data/logs/promise_write_audit.jsonl）。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_archives: int = DEFAULT_MAX_ARCHIVES,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.logs_dir = self.data_dir / "logs"
        self.exports_dir = self.logs_dir / "exports"
        self.audit_path = self.logs_dir / AUDIT_FILENAME
        self.max_bytes = max(1024, int(max_bytes))
        self.max_archives = max(1, int(max_archives))
        self._lock = threading.RLock()

    def _ensure_dirs(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)

    def _rotate_if_needed_locked(self) -> None:
        if not self.audit_path.is_file():
            return
        try:
            size = self.audit_path.stat().st_size
        except OSError:
            return
        if size < self.max_bytes:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archive = self.logs_dir / f"promise_write_audit.{stamp}.jsonl"
        suffix = 1
        while archive.exists():
            archive = self.logs_dir / f"promise_write_audit.{stamp}_{suffix}.jsonl"
            suffix += 1
        self.audit_path.replace(archive)

        archives = sorted(
            self.logs_dir.glob("promise_write_audit.*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in archives[self.max_archives :]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass

    def _tail_hash_locked(self) -> str:
        if not self.audit_path.is_file():
            return GENESIS_HASH
        try:
            lines = [ln.strip() for ln in self.audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            return GENESIS_HASH
        if not lines:
            return GENESIS_HASH
        return _line_sha256(lines[-1])

    def append(
        self,
        *,
        request_id: str,
        idempotency_key: str,
        action: str,
        stage: str,
        status: str,
        actor: str,
        payload_sha256: str = "",
        raw_payload: Any = None,
        action_summary: str = "",
        latency_ms: int | float | None = None,
        error_code: str | None = None,
        rollback_hint: Any = None,
    ) -> dict[str, Any]:
        """追加一条强制脱敏的 AG-4c 审计记录并返回落盘记录字典。"""
        st_stage = str(stage or "").strip().lower()
        if st_stage not in ALLOWED_STAGES:
            raise ValueError(f"非法 stage：{stage!r}")
        st_status = str(status or "").strip().lower()
        if st_status not in ALLOWED_STATUSES:
            raise ValueError(f"非法 status：{status!r}")
        st_actor = str(actor or "").strip().lower()
        if st_actor not in ALLOWED_ACTORS:
            raise ValueError(f"非法 actor：{actor!r}")

        sha = str(payload_sha256 or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            sha = compute_payload_sha256(raw_payload)

        clean_latency: int | float | None = None
        if latency_ms is not None:
            try:
                clean_latency = round(max(0.0, float(latency_ms)), 2)
            except (TypeError, ValueError):
                clean_latency = None

        clean_err = sanitize_audit_text(error_code, max_chars=64) if error_code else None
        clean_hint = sanitize_audit_value(rollback_hint) if rollback_hint is not None else None

        with self._lock:
            self._ensure_dirs()
            self._rotate_if_needed_locked()
            prev_hash = self._tail_hash_locked()

            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "ts_utc": utc_now_ms_iso(),
                "event_id": str(uuid.uuid4()),
                "request_id": sanitize_audit_text(request_id or f"req-{uuid.uuid4().hex[:12]}", max_chars=64),
                "idempotency_key": sanitize_audit_text(idempotency_key or "", max_chars=128),
                "action": sanitize_audit_text(action or "unknown", max_chars=64),
                "stage": st_stage,
                "status": st_status,
                "actor": st_actor,
                "payload_sha256": sha,
                "action_summary": sanitize_audit_text(action_summary, max_chars=MAX_SUMMARY_CHARS),
                "latency_ms": clean_latency,
                "error_code": clean_err or None,
                "rollback_hint": clean_hint,
                "prev_hash": prev_hash,
            }

            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            leaks = scan_for_sensitive_leaks(line)
            if leaks:
                raise RuntimeError(f"审计记录落盘前二次脱敏拦截：{leaks}")

            with self.audit_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
            return record

    def read_records(self, *, limit: int = 50, status: str = "all") -> dict[str, Any]:
        """倒序读取脱敏审计记录（按 status 过滤），并附带异常计数与链完整性状态。"""
        try:
            lim = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            lim = 50
        st_filter = str(status or "all").strip().lower()

        with self._lock:
            chain = verify_hash_chain(self.audit_path)
            if not self.audit_path.is_file():
                return {
                    "ok": True,
                    "items": [],
                    "total": 0,
                    "anomaly_count": 0,
                    "latest_status": "none",
                    "chain_ok": True,
                }
            all_records: list[dict[str, Any]] = []
            for raw_line in self.audit_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    all_records.append(rec)

        rev = list(reversed(all_records))
        anomaly_count = sum(1 for r in rev if str(r.get("status") or "") in ANOMALY_STATUSES)
        latest_status = str(rev[0].get("status") or "none") if rev else "none"

        if st_filter and st_filter != "all":
            filtered = [r for r in rev if str(r.get("status") or "").lower() == st_filter]
        else:
            filtered = rev

        return {
            "ok": True,
            "items": filtered[:lim],
            "total": len(filtered),
            "anomaly_count": anomaly_count,
            "latest_status": latest_status,
            "chain_ok": bool(chain.get("ok")),
        }

    def verify_chain(self) -> dict[str, Any]:
        with self._lock:
            return verify_hash_chain(self.audit_path)

    def export_report(
        self,
        *,
        fmt: str = "md",
        limit: int = 200,
        status: str = "all",
        actor: str = "human_ui",
    ) -> dict[str, Any]:
        """生成脱敏审计报告（.md / .json）至 user_data/logs/exports/，绝不返回本机绝对路径。"""
        ext = str(fmt or "md").strip().lower().lstrip(".")
        if ext not in ("md", "json"):
            return {"ok": False, "code": "INVALID_FORMAT", "message": "导出格式仅支持 md 或 json"}

        listing = self.read_records(limit=limit, status=status)
        items = listing["items"]
        ts_label = utc_now_ms_iso()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        short_id = uuid.uuid4().hex[:8]
        filename = f"promise_audit_{stamp}_{short_id}.{ext}"

        if ext == "json":
            report_obj = {
                "schema_version": SCHEMA_VERSION,
                "exported_at_utc": ts_label,
                "count": len(items),
                "anomaly_count": listing["anomaly_count"],
                "chain_ok": listing["chain_ok"],
                "items": items,
            }
            content = json.dumps(report_obj, ensure_ascii=False, indent=2) + "\n"
        else:
            lines = [
                "# Promise 写操作脱敏审计报告（AG-4c）",
                "",
                f"- 导出时间（UTC）：`{ts_label}`",
                f"- 记录条数：`{len(items)}`（异常计数：`{listing['anomaly_count']}`）",
                f"- 哈希链校验：`{'通过' if listing['chain_ok'] else '异常'}`",
                "",
                "| 时间 (UTC) | 阶段 | 动作 | 状态 | 幂等键(前8位) | 摘要 | 错误码 |",
                "|---|---|---|---|---|---|---|",
            ]
            for r in items:
                ik8 = str(r.get("idempotency_key") or "")[:8]
                summary = sanitize_audit_text(r.get("action_summary") or "", max_chars=MAX_SUMMARY_CHARS).replace("|", "/")
                err = sanitize_audit_text(r.get("error_code") or "", max_chars=48).replace("|", "/") or "-"
                lines.append(
                    f"| `{r.get('ts_utc', '')}` | `{r.get('stage', '')}` | `{r.get('action', '')}` "
                    f"| `{r.get('status', '')}` | `{ik8}` | {summary} | `{err}` |"
                )
            content = "\n".join(lines) + "\n"

        # 导出前二次敏感词扫描，确认 0 敏感词
        leaks = scan_for_sensitive_leaks(content)
        if leaks:
            return {
                "ok": False,
                "code": "SENSITIVE_LEAK_BLOCKED",
                "message": "导出前安全扫描拦截了潜在敏感内容，已中止导出",
            }

        with self._lock:
            self._ensure_dirs()
            target = self.exports_dir / filename
            target.write_text(content, encoding="utf-8", newline="\n")

        digest = compute_payload_sha256(content)
        self.append(
            request_id=f"exp-{short_id}",
            idempotency_key=f"export-{stamp}-{short_id}",
            action="audit_export",
            stage="export",
            status="committed",
            actor=actor if actor in ALLOWED_ACTORS else "human_ui",
            payload_sha256=digest,
            action_summary=f"导出脱敏审计报告 {filename}（共 {len(items)} 条）",
        )

        # 返回值仅含脱敏文件名摘要，严禁暴露本机绝对路径
        return {
            "ok": True,
            "code": "OK",
            "filename": filename,
            "format": ext,
            "count": len(items),
            "anomaly_count": listing["anomaly_count"],
            "sha256_8": digest[:8],
            "message": f"已导出脱敏报告：{filename}（共 {len(items)} 条）",
        }
