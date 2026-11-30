"""全局热键（指令条）的候选与回退。

M3 DoD 要求「热键回退可用」：`Ctrl+Alt+Space` 常被启动器/输入法占用，
注册失败必须自动降级到备选，而不是让指令条彻底打不开。

本模块只做"从候选里挑一个能注册的"，真正的 RegisterHotKey 由壳层注入，
因此可以完全无头测试。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

DEFAULT_HOTKEY = "Ctrl+Alt+Space"

# 顺序即优先级：第一项是计划书约定的默认值
CANDIDATES: tuple[str, ...] = (
    DEFAULT_HOTKEY,
    "Ctrl+Shift+Space",
    "Ctrl+Alt+P",
    "Alt+`",
)

_MODIFIERS = ("Ctrl", "Alt", "Shift", "Win")


def normalize(combo: str) -> str:
    """把 'ctrl+alt+space' / 'CTRL + ALT + SPACE' 归一成 'Ctrl+Alt+Space'。

    修饰键按固定顺序输出，主键保留原样（大小写不敏感，但单字符统一大写）。
    """
    if not isinstance(combo, str) or not combo.strip():
        raise ValueError("热键不能为空")
    parts = [p.strip() for p in combo.replace(" ", "").split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"热键至少需要一个修饰键：{combo!r}")
    mods, keys = [], []
    for p in parts:
        low = p.lower()
        canon = {"ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win", "meta": "Win"}.get(low)
        if canon:
            mods.append(canon)
        else:
            keys.append(p.upper() if len(p) == 1 else p.capitalize())
    if not mods:
        raise ValueError(f"热键缺少修饰键：{combo!r}")
    if len(keys) != 1:
        raise ValueError(f"热键必须且只能有一个主键：{combo!r}")
    ordered = [m for m in _MODIFIERS if m in mods]
    return "+".join(ordered + keys)


@dataclass(frozen=True)
class Resolution:
    hotkey: str | None
    degraded: bool
    tried: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.hotkey is not None


def resolve(
    requested: str | None,
    is_available: Callable[[str], bool],
    *,
    candidates: tuple[str, ...] = CANDIDATES,
) -> Resolution:
    """挑一个能注册的热键。

    先试请求值，再按候选顺序试；全失败返回 hotkey=None（壳层应禁用指令条而不是崩溃）。
    degraded=True 表示"用的不是你想要的那个键"。
    """
    tried: list[str] = []
    first: str | None = None

    ordered: list[str] = []
    if requested:
        try:
            first = normalize(requested)
            ordered.append(first)
        except ValueError:
            pass
    for c in candidates:
        n = normalize(c)
        if n not in ordered:
            ordered.append(n)

    for combo in ordered:
        tried.append(combo)
        try:
            if is_available(combo):
                return Resolution(hotkey=combo, degraded=(first is not None and combo != first), tried=tried)
        except Exception:  # noqa: BLE001 - 注册探测失败按不可用处理
            continue
    return Resolution(hotkey=None, degraded=first is not None, tried=tried)
