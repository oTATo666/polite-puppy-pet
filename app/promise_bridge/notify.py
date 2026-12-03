"""诺言通知闸门：L1/L2/L3 分级、Win32 全屏免打扰、10s 合并、5min 冷却、每日 20 条上限。"""
from __future__ import annotations

import ctypes
import sys
import time
from datetime import date
from typing import Any, Callable

from app.promise_bridge.diff import LEVEL_L1, LEVEL_L2, LEVEL_L3, BridgeEvent

QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
_QUIET_STATES = frozenset({QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE})

DEFAULT_MERGE_WINDOW_S = 10.0
DEFAULT_COOLDOWN_S = 300.0
DEFAULT_DAILY_CAP = 20


def is_fullscreen_quiet() -> bool:
    """调用 Win32 SHQueryUserNotificationState 检测全屏/演示免打扰状态。"""
    if sys.platform != "win32":
        return False
    try:
        state = ctypes.c_int(0)
        hr = int(ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)))
        if hr == 0:
            return int(state.value) in _QUIET_STATES
    except Exception:  # noqa: BLE001
        pass
    return False


class PromiseNotifier:
    """带全屏免打扰、10s 合并、5min 冷却与每日 20 条上限的通知调度器。"""

    def __init__(
        self,
        *,
        merge_window_s: float = DEFAULT_MERGE_WINDOW_S,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        daily_cap: int = DEFAULT_DAILY_CAP,
        respect_fullscreen: bool = True,
        on_bubble: Callable[[str], None] | None = None,
        on_toast: Callable[[str, str], None] | None = None,
        fullscreen_fn: Callable[[], bool] | None = None,
        clock_fn: Callable[[], float] | None = None,
        today_fn: Callable[[], date] | None = None,
    ) -> None:
        self.merge_window_s = float(merge_window_s)
        self.cooldown_s = float(cooldown_s)
        self.daily_cap = int(daily_cap)
        self.respect_fullscreen = bool(respect_fullscreen)
        self._on_bubble = on_bubble
        self._on_toast = on_toast
        self._fullscreen_fn = fullscreen_fn or is_fullscreen_quiet
        self._clock = clock_fn or time.monotonic
        self._today = today_fn or date.today

        self._last_sent_by_key: dict[str, float] = {}
        self._last_sent_by_kind: dict[str, float] = {}
        self._sent_date: date = self._today()
        self._sent_today: int = 0
        self.suppressed_count: int = 0

    def _reset_day_if_needed(self) -> None:
        cur = self._today()
        if cur != self._sent_date:
            self._sent_date = cur
            self._sent_today = 0

    def dispatch(self, events: list[BridgeEvent]) -> dict[str, Any]:
        """按分级与节流策略派发事件，返回本次派发/静默统计。"""
        self._reset_day_if_needed()
        if not events:
            return {"sent": 0, "suppressed": 0, "reason": "empty"}

        if self.respect_fullscreen and self._fullscreen_fn():
            self.suppressed_count += len(events)
            return {"sent": 0, "suppressed": len(events), "reason": "fullscreen_quiet"}

        now = self._clock()
        sent = 0
        suppressed = 0

        # 过滤：L3 静默不打扰；5min 同键冷却；10s 同类合并
        eligible: list[BridgeEvent] = []
        for ev in events:
            if ev.level == LEVEL_L3:
                suppressed += 1
                continue
            last_k = self._last_sent_by_key.get(ev.dedupe_key)
            if last_k is not None and (now - last_k) < self.cooldown_s:
                suppressed += 1
                continue
            last_kind = self._last_sent_by_kind.get(ev.kind)
            if last_kind is not None and (now - last_kind) < self.merge_window_s:
                suppressed += 1
                continue
            eligible.append(ev)

        if not eligible:
            self.suppressed_count += suppressed
            return {"sent": 0, "suppressed": suppressed, "reason": "throttled_or_l3"}

        # 同一批次内按 kind 合并为一条，避免弹窗刷屏
        grouped: dict[str, list[BridgeEvent]] = {}
        for ev in eligible:
            grouped.setdefault(ev.kind, []).append(ev)

        for kind, group in grouped.items():
            if self._sent_today >= self.daily_cap:
                suppressed += len(group)
                continue
            top = group[0]
            has_l1 = any(e.level == LEVEL_L1 for e in group)
            title = top.title if len(group) == 1 else f"{top.title}（共 {len(group)} 条）"
            msg = top.message if len(group) == 1 else f"{top.message} 等 {len(group)} 项"

            if self._on_bubble:
                try:
                    self._on_bubble(f"{title}：{msg}")
                except Exception:  # noqa: BLE001
                    pass
            if has_l1 and self._on_toast:
                try:
                    self._on_toast(title, msg)
                except Exception:  # noqa: BLE001
                    pass

            for e in group:
                self._last_sent_by_key[e.dedupe_key] = now
            self._last_sent_by_kind[kind] = now
            self._sent_today += 1
            sent += 1

        self.suppressed_count += suppressed
        return {"sent": sent, "suppressed": suppressed, "daily_sent": self._sent_today}
