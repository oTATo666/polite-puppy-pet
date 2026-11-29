"""诺言只读宽容采集器（禁代理、短超时、探活短路、缺字段降级、命令脱敏）。

纯只读：仅 GET healthz / pending-cards / codex-bar / preferences / live-analysis，
绝不触碰任何写接口或 /api/r2/resolve，绝不 import 诺言源码。
http.client 直连 host:port，不读取 HTTP_PROXY 等系统代理（等价 trust_env=False）。
"""
from __future__ import annotations

import http.client
import json
import socket
import time
from typing import Any
from urllib.parse import urlsplit

from app.assistant.collectors import base

DEFAULT_BASE_URL = "http://127.0.0.1:7100"


class PromiseCollector:
    def __init__(
        self,
        cfg: dict | None = None,
        *,
        base_url: str | None = None,
        connect_timeout_s: float | None = None,
        read_timeout_s: float | None = None,
        total_budget_s: float | None = None,
    ) -> None:
        promise = (cfg or {}).get("promise", {})
        url = base_url or promise.get("base_url") or DEFAULT_BASE_URL
        parts = urlsplit(url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or 7100
        self.connect_timeout = float(
            connect_timeout_s if connect_timeout_s is not None
            else promise.get("connect_timeout_s", 1.5)
        )
        self.read_timeout = float(
            read_timeout_s if read_timeout_s is not None
            else promise.get("read_timeout_s", 3.0)
        )
        self.total_budget = float(
            total_budget_s if total_budget_s is not None
            else promise.get("total_budget_s", 10)
        )
        self._deadline = 0.0

    def _get(self, path: str) -> tuple[Any, str | None]:
        """返回 (解析后的 JSON 或 None, 错误描述或 None)。绝不抛异常给调用方。"""
        if time.monotonic() >= self._deadline:
            return None, "total_budget_exceeded"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.connect_timeout)
        try:
            conn.request("GET", path, headers={"Accept": "application/json"})
            if conn.sock is not None:
                conn.sock.settimeout(self.read_timeout)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return None, f"http_{resp.status}"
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

    def collect(self) -> dict:
        self._deadline = time.monotonic() + self.total_budget
        warnings: list[str] = []
        result: dict[str, Any] = {
            "online": False,
            "warnings": warnings,
            "pending_cards": [],
            "quota": {},
            "preferences": {},
            "tasks": {},
        }

        health, err = self._get("/healthz")
        if err is not None or health is None:
            warnings.append(f"healthz 探活失败（{err}），短路返回 offline")
            return result
        result["online"] = True

        cards_raw, err = self._get("/api/r2/pending-cards")
        if err is not None:
            warnings.append(f"pending-cards 读取失败（{err}）")
        else:
            for card in base.as_list(cards_raw, "cards", "items", "pending"):
                if not isinstance(card, dict):
                    continue
                sha = base.tolerant_get(card, "summary_sha256", warnings, "card", "")
                result["pending_cards"].append({
                    "confirm_id": base.tolerant_get(card, "confirm_id", warnings, "card"),
                    "action": base.tolerant_get(card, "action", warnings, "card"),
                    "target_display": base.desensitize_target(
                        base.tolerant_get(card, "target_path_or_command", warnings, "card", "")
                    ),
                    "risk_label": base.tolerant_get(card, "risk_label", warnings, "card"),
                    "summary_sha256_8": str(sha)[:8],
                    "expires_at": base.tolerant_get(card, "expires_at", warnings, "card"),
                    "status": base.tolerant_get(card, "status", warnings, "card"),
                })

        quota_raw, err = self._get("/api/quota/codex-bar")
        if err is not None:
            warnings.append(f"codex-bar 读取失败（{err}）")
        elif isinstance(quota_raw, dict):
            has_est = bool(quota_raw.get("has_estimated", False))
            result["quota"] = {
                "pill_summary": base.tolerant_get(quota_raw, "pill_summary", warnings, "quota"),
                "pill_severity": base.tolerant_get(quota_raw, "pill_severity", warnings, "quota"),
                "has_estimated": has_est,
                "estimated_mark": "估" if has_est else "",
                "total_tokens_today": base.tolerant_get(quota_raw, "total_tokens_today", warnings, "quota", 0),
                "total_cost_usd_today": base.tolerant_get(quota_raw, "total_cost_usd_today", warnings, "quota", 0),
            }

        pref_raw, err = self._get("/api/quota/preferences")
        if err is not None:
            warnings.append(f"preferences 读取失败（{err}）")
        elif isinstance(pref_raw, dict):
            result["preferences"] = {
                key: pref_raw[key]
                for key in ("amber_threshold_pct", "red_threshold_pct", "hard_brake_enabled", "currency", "timezone")
                if key in pref_raw
            }

        tasks_raw, err = self._get("/api/tasks/live-analysis")
        if err is not None:
            warnings.append(f"live-analysis 读取失败（{err}）")
        elif isinstance(tasks_raw, dict):
            active = base.as_list(tasks_raw, "active_tasks")
            recent = base.as_list(tasks_raw, "recent_tasks")
            result["tasks"] = {
                "has_active_tasks": bool(tasks_raw.get("has_active_tasks", bool(active))),
                "active_count": len(active),
                "recent_count": len(recent),
            }
        return result


def collect_promise(cfg: dict | None = None, **kwargs: Any) -> dict:
    return PromiseCollector(cfg, **kwargs).collect()