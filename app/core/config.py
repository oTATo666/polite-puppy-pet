"""config.json 加载与原子保存。

结构性收件人锁死：配置中出现任何收件人字段一律拒绝加载。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "schema_version": 1,
    "nightly": {
        "time": "23:30",
        "window_start": "23:30",
        "lease_minutes": 20,
        "max_send_retries": 3,
        "health_alert_hours": 26,
    },
    "report": {
        "max_items_per_section": 5,
        "max_field_chars": 80,
        "path_tail_levels": 2,
    },
    "mail": {
        "enabled": False,
        "smtp_host": "",
        "smtp_port": 465,
        "smtp_ssl": True,
    },
    "scan": {
        "roots": [],
        "ignore": [
            "node_modules",
            ".venv",
            "voice-clone-env",
            "_internal",
            ".git",
            "__pycache__",
            "dist",
            "build",
            "*.tmp",
            "*.bak",
        ],
        "max_files_per_dir": 20000,
        "timeout_s": 5,
    },
    "promise": {
        "enabled": False,
        "promise_write_enabled": False,
        "base_url": "http://127.0.0.1:7100",
        "web_url": "https://37nbt48zmo8efo7jnqv.traesite.cn/",
        "trust_env": False,
        "connect_timeout_s": 1.5,
        "read_timeout_s": 3.0,
        "total_budget_s": 10,
        "poll_active_s": 8,
        "poll_idle_s": 30,
        "notify_merge_s": 10,
        "notify_cooldown_s": 300,
        "notify_daily_cap": 20,
        "respect_fullscreen": True,
    },
    "verify": {
        "watch_dirs": [],
        "default_profile": "promise_style",
        "max_members": 50000,
        "max_compression_ratio": 200,
        "timeout_s": 120,
        "max_nesting_depth": 2,
    },
    "archaeology": {
        "archive_root": "",
        "min_age_days": 30,
        "cross_drive": "block",
    },
    "commitments": {
        "lookback_days": 7,
        "max_emails_per_run": 200,
        "batch_budget_s": 600,
    },
    "hotkeys": {
        "command_bar": "Ctrl+Alt+Space",
    },
    "skin": {
        "active_pack": "chibi_desk_v4",
        "overrides": {},
        "auto_bg_remove_model": "isnet-anime",
    },
    "pet_window": {
        "size_preset": "medium",
        "on_top": True,
    },
    "voice": {
        "muted": False,
        "nfe_step": 12,
        "speed": 1.15,
        "cloud": {
            "enabled": False,
            "provider": "siliconflow",
            "voice": "",
            "reference_id": "",
            "model": "",
        },
    },
    "platform_hub": {
        "expose_status_api": False,
        "status_api_port": 7205,
        "campus_bridge_url": "http://127.0.0.1:7210",
        "ollama_url": "http://127.0.0.1:11434",
        "links": [
            {
                "id": "promise_web",
                "label": "线上诺言",
                "url": "https://37nbt48zmo8efo7jnqv.traesite.cn/",
            },
            {
                "id": "promise_lite",
                "label": "PROMISE Hybrid Lite",
                "url": "https://promise-hybrid-lite.web.app",
            },
            {
                "id": "github",
                "label": "GitHub",
                "url": "https://github.com/oTATo666",
            },
        ],
    },
    "treppenwitz": {
        "python": "",
        "root": "",
        "timeout_s": 5.0,
    },
}

_FORBIDDEN_KEYS = {
    "recipient",
    "recipients",
    "recipient_email",
    "to_email",
    "to_address",
    "mail_to",
    "email_to",
    "cc",
    "bcc",
}


class ConfigError(ValueError):
    pass


class ConfigRecipientError(ConfigError):
    """配置中出现收件人字段：结构性锁死，拒绝加载。"""


def _reject_recipient_fields(node: Any, trail: str = "$") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).strip().lower() in _FORBIDDEN_KEYS:
                raise ConfigRecipientError(
                    f"config.json 禁止收件人字段 '{key}'（位置 {trail}）；"
                    "收件人恒等于 SMTP 登录账号本人，不可配置"
                )
            _reject_recipient_fields(value, f"{trail}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _reject_recipient_fields(value, f"{trail}[{i}]")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def default_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULTS)


def load_config(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return default_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config.json 解析失败: {exc.msg} (line {exc.lineno})") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config.json 顶层必须是 JSON 对象")
    _reject_recipient_fields(raw)
    return _deep_merge(DEFAULTS, raw)


def save_config(path: Path, cfg: dict[str, Any]) -> None:
    _reject_recipient_fields(cfg)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)