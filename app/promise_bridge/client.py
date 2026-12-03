"""诺言只读 HTTP 客户端：禁代理、禁重定向、短超时、≤256KB 硬上限、仅限回环。"""
from __future__ import annotations

import http.client
import json
import socket
from typing import Any

from app.promise_bridge import adapters
from app.promise_bridge.contract import (
    MAX_RESPONSE_BYTES,
    RouteNotAllowedError,
    Snapshot,
    validate_loopback_base_url,
    validate_readonly_path,
)

DEFAULT_CONNECT_TIMEOUT_S = 1.5
DEFAULT_READ_TIMEOUT_S = 3.0


class PromiseClient:
    """基于 http.client 的纯只读回环客户端（天然 trust_env=False、allow_redirects=False）。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:7100",
        *,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.host, self.port = validate_loopback_base_url(base_url)
        self.base_url = f"http://{self.host}:{self.port}"
        self.connect_timeout_s = float(connect_timeout_s)
        self.read_timeout_s = float(read_timeout_s)
        self.max_bytes = int(max_bytes)

    def get_json(self, path: str) -> tuple[Any, str | None]:
        """对白名单只读路径发起 GET：禁代理、禁重定向、流式硬上限 ≤256KB。"""
        safe_path = validate_readonly_path(path)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.connect_timeout_s)
        try:
            conn.request(
                "GET",
                safe_path,
                headers={"Accept": "application/json", "Connection": "close"},
            )
            if conn.sock is not None:
                conn.sock.settimeout(self.read_timeout_s)
            resp = conn.getresponse()
            # 严禁跟随任何 3xx 重定向（allow_redirects=False）
            if 300 <= resp.status < 400:
                return None, f"redirect_blocked:{resp.status}"
            if resp.status != 200:
                return None, f"http_{resp.status}"
            # 流式读取最多 max_bytes + 1 字节，超限立即中止防 OOM
            raw = resp.read(self.max_bytes + 1)
            if len(raw) > self.max_bytes:
                return None, f"response_too_large:>{self.max_bytes}"
            try:
                return json.loads(raw.decode("utf-8")), None
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None, "invalid_json"
        except (socket.timeout, TimeoutError):
            return None, "timeout"
        except (OSError, http.client.HTTPException) as exc:
            return None, f"connect_error:{type(exc).__name__}"
        finally:
            conn.close()

    def fetch_snapshot(self) -> Snapshot:
        """探活 /healthz 后按协议版本自适应拉取只读快照；离线立即短路返回 offline。"""
        warnings: list[str] = []
        health, err = self.get_json("/healthz")
        if err is not None or health is None:
            return Snapshot(
                online=False,
                protocol_version=adapters.VERSION_UNKNOWN,
                warnings=(f"healthz 探活失败（{err}）",),
            )

        ver = adapters.detect_protocol_version(health)
        if ver == adapters.VERSION_V30:
            snap_raw, snap_err = self.get_json("/api/v3/snapshot")
            if snap_err is None and snap_raw is not None:
                return adapters.adapt_v30(snapshot_payload=snap_raw, warnings=warnings)
            warnings.append(f"v3 快照端点不可用（{snap_err}），回退 v1.5 只读端点")

        cards, err = self.get_json("/api/r2/pending-cards")
        if err is not None:
            warnings.append(f"pending-cards 失败（{err}）")
        quota, err = self.get_json("/api/quota/codex-bar")
        if err is not None:
            warnings.append(f"codex-bar 失败（{err}）")
        tasks, err = self.get_json("/api/tasks/live-analysis")
        if err is not None:
            warnings.append(f"live-analysis 失败（{err}）")
        return adapters.adapt_v15(
            health=health,
            pending_cards=cards,
            quota=quota,
            tasks=tasks,
            warnings=warnings,
            protocol_version=ver,
        )
