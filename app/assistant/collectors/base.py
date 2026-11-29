"""采集器共享工具：路径脱敏（仅留最后两级）、命令脱敏（首词+总长）、宽容取字段。"""
from __future__ import annotations

from pathlib import PureWindowsPath
from typing import Any


def path_tail(path: Any, levels: int = 2) -> str:
    """路径最多保留最后 levels 级，杜绝完整路径外泄。"""
    text = str(path).replace("\\", "/").rstrip("/")
    if not text:
        return ""
    parts = [p for p in text.split("/") if p]
    return "/".join(parts[-levels:]) if parts else ""


def desensitize_target(value: Any, levels: int = 2) -> str:
    """命令行仅保留首词 + 总长；纯路径仅留最后两级。绝不暴露完整参数。"""
    text = str(value)
    tokens = text.split()
    if len(tokens) > 1:
        return f"{tokens[0]} …(len={len(text)})"
    return path_tail(text, levels)


def tolerant_get(
    data: Any, key: str, warnings: list[str], label: str, default: Any = "未知"
) -> Any:
    """宽容读取：缺字段降级默认值并写 warning；未知字段由调用方只取已知键自然忽略。"""
    if isinstance(data, dict) and key in data and data[key] is not None:
        return data[key]
    warnings.append(f"{label}.{key} 缺失，降级为 {default!r}")
    return default


def as_list(data: Any, *keys: str) -> list:
    """从响应中宽容提取列表：支持顶层 list 或 dict 下若干候选键。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def drive_or_abs_or_dotdot(name: str) -> bool:
    """Zip Slip / 绝对路径 / 盘符成员判定（验包与采集共用）。"""
    norm = name.replace("\\", "/")
    if norm.startswith("/"):
        return True
    if ".." in norm.split("/"):
        return True
    if PureWindowsPath(name).drive:
        return True
    return False