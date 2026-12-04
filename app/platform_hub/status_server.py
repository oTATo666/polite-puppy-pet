"""AG-5 反向只读状态服务（默认关闭，仅绑 127.0.0.1:7205）。

硬安全约束：
- 默认不启动（0 监听端口、0 线程）；开启后仅绑定 127.0.0.1；
- 仅允许 GET /healthz 与 GET /api/puppy/status（其余路径 404，非 GET 返回 405）；
- 响应体严格白名单化：仅含版本、当前形态/皮肤、自监控健康态、最新日报日期、未处理承诺数；
  严禁暴露任何聊天正文、邮件内容、凭据或绝对路径；
- 支持 1s 内优雅退出并释放端口。
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from app.promise_bridge.contract import clean_text

DEFAULT_STATUS_API_HOST = "127.0.0.1"
DEFAULT_STATUS_API_PORT = 7205

ALLOWED_STATUS_PATHS: frozenset[str] = frozenset({
    "/healthz",
    "/api/puppy/status",
})

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]")


def _safe_identifier(value: Any, *, default: str = "", max_chars: int = 64) -> str:
    cleaned = clean_text(value or "", max_chars=max_chars)
    cleaned = _SAFE_TOKEN_RE.sub("", cleaned)
    return cleaned or default


def sanitize_public_status(raw: dict[str, Any] | None) -> dict[str, Any]:
    """严格白名单投影：剔除所有未授权字段与任何潜在路径/正文信息。"""
    src = raw if isinstance(raw, dict) else {}

    version = _safe_identifier(src.get("version"), default="unknown", max_chars=32)
    active_form = _safe_identifier(src.get("active_form"), default="academy", max_chars=32)
    active_skin = _safe_identifier(src.get("active_skin"), default="unknown", max_chars=64)

    health_ok_raw = src.get("health_ok")
    if isinstance(health_ok_raw, bool):
        health_ok = health_ok_raw
        health_status = "ok" if health_ok else "alert"
    else:
        health_ok = False
        health_status = "unknown"

    report_date_raw = clean_text(src.get("latest_report_date") or "", max_chars=16)
    latest_report_date = report_date_raw if _DATE_RE.match(report_date_raw) else ""

    open_raw = src.get("open_commitments_count", 0)
    try:
        open_count = max(0, int(open_raw)) if not isinstance(open_raw, bool) else 0
    except (TypeError, ValueError):
        open_count = 0

    return {
        "service": "polite-puppy-next",
        "version": version,
        "active_form": active_form,
        "active_skin": active_skin,
        "health_ok": health_ok,
        "health_status": health_status,
        "latest_report_date": latest_report_date,
        "open_commitments_count": open_count,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


class _FastStopThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class PuppyStatusServer:
    """可选本机只读状态桥：仅绑 127.0.0.1，仅开放 GET /healthz 与 /api/puppy/status。"""

    def __init__(
        self,
        status_provider: Callable[[], dict[str, Any]],
        *,
        port: int = DEFAULT_STATUS_API_PORT,
        version: str = "4.2.0.dev0",
    ) -> None:
        port_int = int(port)
        if not (0 <= port_int <= 65535):
            raise ValueError(f"非法端口：{port}")
        self._host = DEFAULT_STATUS_API_HOST
        self._requested_port = port_int
        self._bound_port: int | None = None
        self._version = _safe_identifier(version, default="unknown", max_chars=32)
        self._status_provider = status_provider
        self._lock = threading.Lock()
        self._server: _FastStopThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.last_error: str = ""

    @property
    def running(self) -> bool:
        with self._lock:
            return (
                self._server is not None
                and self._thread is not None
                and self._thread.is_alive()
            )

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._bound_port if self._bound_port is not None else self._requested_port

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    def start(self) -> bool:
        with self._lock:
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                return True
            self.last_error = ""
            status_provider = self._status_provider
            version = self._version

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def _send_json(
                    self,
                    status: int,
                    payload: dict[str, Any],
                    *,
                    extra_headers: dict[str, str] | None = None,
                ) -> None:
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    if extra_headers:
                        for k, v in extra_headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(raw)

                def _reject_method(self) -> None:
                    self._send_json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"error": "method_not_allowed"},
                        extra_headers={"Allow": "GET"},
                    )

                def do_GET(self) -> None:  # noqa: N802
                    clean_path = self.path.split("?", 1)[0].split("#", 1)[0]
                    if clean_path == "/healthz":
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "service": "polite-puppy-next",
                                "version": version,
                            },
                        )
                        return
                    if clean_path == "/api/puppy/status":
                        try:
                            raw_status = status_provider()
                        except Exception:  # noqa: BLE001 - 严禁向外泄露异常细节或堆栈路径
                            raw_status = {"version": version}
                        self._send_json(HTTPStatus.OK, sanitize_public_status(raw_status))
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

                def do_POST(self) -> None:  # noqa: N802
                    self._reject_method()

                def do_PUT(self) -> None:  # noqa: N802
                    self._reject_method()

                def do_DELETE(self) -> None:  # noqa: N802
                    self._reject_method()

                def do_PATCH(self) -> None:  # noqa: N802
                    self._reject_method()

                def do_HEAD(self) -> None:  # noqa: N802
                    self._reject_method()

                def do_OPTIONS(self) -> None:  # noqa: N802
                    self._reject_method()

            try:
                httpd = _FastStopThreadingHTTPServer((self._host, self._requested_port), Handler)
            except OSError as exc:
                self.last_error = f"bind_failed:{type(exc).__name__}"
                return False

            self._bound_port = int(httpd.server_address[1])
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.05},
                name="ppn-status-server",
                daemon=True,
            )
            self._server = httpd
            self._thread = thread
            thread.start()
            return True

    def stop(self, timeout: float = 1.0) -> bool:
        with self._lock:
            httpd = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._bound_port = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None:
            thread.join(timeout=max(0.05, float(timeout)))
            return not thread.is_alive()
        return True

    def info(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "host": self._host,
            "port": self.port,
            "base_url": self.base_url,
            "endpoints": sorted(ALLOWED_STATUS_PATHS),
            "last_error": self.last_error,
        }
