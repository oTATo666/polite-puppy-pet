"""AG-5 多平台互联中枢（只读探测 + 可选本机只读状态桥）。

严格遵守零源码耦合：不 import 诺言或校园伴读源码，仅通过本机回环 HTTP 通信。
"""
from app.platform_hub.connectors import (
    DEFAULT_CAMPUS_BRIDGE_URL,
    DEFAULT_OLLAMA_URL,
    DEFAULT_PROMISE_CORE_URL,
    loopback_get_json,
    probe_all_platforms,
    probe_campus_bridge,
    probe_ollama,
    probe_promise_core,
    sanitize_links,
    validate_hub_link,
)
from app.platform_hub.status_server import (
    DEFAULT_STATUS_API_HOST,
    DEFAULT_STATUS_API_PORT,
    PuppyStatusServer,
    sanitize_public_status,
)

__all__ = [
    "DEFAULT_CAMPUS_BRIDGE_URL",
    "DEFAULT_OLLAMA_URL",
    "DEFAULT_PROMISE_CORE_URL",
    "DEFAULT_STATUS_API_HOST",
    "DEFAULT_STATUS_API_PORT",
    "PuppyStatusServer",
    "loopback_get_json",
    "probe_all_platforms",
    "probe_campus_bridge",
    "probe_ollama",
    "probe_promise_core",
    "sanitize_links",
    "sanitize_public_status",
    "validate_hub_link",
]
