"""诺言自适应轮询器：活跃 8s / 空闲 30s、离线 30→60→120→300s 退避、1s 内优雅退出。"""
from __future__ import annotations

import threading
from typing import Any, Callable

from app.promise_bridge.client import PromiseClient
from app.promise_bridge.contract import Snapshot
from app.promise_bridge.diff import diff_snapshots
from app.promise_bridge.notify import PromiseNotifier

OFFLINE_BACKOFF_SEQ: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0)
DEFAULT_ACTIVE_INTERVAL_S = 8.0
DEFAULT_IDLE_INTERVAL_S = 30.0


class PromisePoller:
    """受控后台轮询线程：enabled=False 时绝不启动线程、绝不发起任何网络请求。"""

    def __init__(
        self,
        client: PromiseClient,
        *,
        notifier: PromiseNotifier | None = None,
        active_interval_s: float = DEFAULT_ACTIVE_INTERVAL_S,
        idle_interval_s: float = DEFAULT_IDLE_INTERVAL_S,
        backoff_seq: tuple[float, ...] = OFFLINE_BACKOFF_SEQ,
        on_snapshot: Callable[[Snapshot], None] | None = None,
    ) -> None:
        self.client = client
        self.notifier = notifier
        self.active_interval_s = float(active_interval_s)
        self.idle_interval_s = float(idle_interval_s)
        self.backoff_seq = tuple(float(x) for x in backoff_seq) or OFFLINE_BACKOFF_SEQ
        self._on_snapshot = on_snapshot

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

        self.state: str = "disabled"  # disabled / offline / online / degraded
        self.consecutive_failures: int = 0
        self.last_snapshot: Snapshot | None = None
        self.last_interval_s: float = self.idle_interval_s

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def next_interval(self, snapshot: Snapshot) -> float:
        """计算下一次轮询间隔（纯逻辑，便于单测验证 8s/30s 与 30→60→120→300s 退避）。"""
        if not snapshot.online:
            idx = min(max(0, self.consecutive_failures - 1), len(self.backoff_seq) - 1)
            return self.backoff_seq[idx]
        return self.active_interval_s if snapshot.has_activity else self.idle_interval_s

    def poll_once(self) -> Snapshot:
        """执行一次只读拉取、更新连接状态机并触发差分通知。"""
        snap = self.client.fetch_snapshot()
        with self._lock:
            prev = self.last_snapshot
            self.last_snapshot = snap
            if not snap.online:
                self.consecutive_failures += 1
                self.state = "offline"
            else:
                self.consecutive_failures = 0
                self.state = "degraded" if snap.warnings else "online"
            self.last_interval_s = self.next_interval(snap)

        if self.notifier is not None:
            evs = diff_snapshots(prev, snap)
            if evs:
                self.notifier.dispatch(evs)
        if self._on_snapshot:
            try:
                self._on_snapshot(snap)
            except Exception:  # noqa: BLE001
                pass
        return snap

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._wake_event.clear()
            self.state = "offline"
            self._thread = threading.Thread(target=self._run_loop, name="ppn-promise-poller", daemon=True)
            self._thread.start()
            return True

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            snap = self.poll_once()
            wait_s = self.next_interval(snap)
            # 用 stop_event / wake_event 阻塞，stop() 可在毫秒级唤醒退出
            if self._stop_event.wait(timeout=wait_s):
                break
            if self._wake_event.is_set():
                self._wake_event.clear()

    def trigger_refresh(self) -> Snapshot:
        """同步触发一次立即刷新（供 UI 手动刷新按钮调用）。"""
        return self.poll_once()

    def stop(self, timeout: float = 1.0) -> bool:
        """在 <= timeout 秒内优雅停止轮询线程，杜绝僵尸线程。"""
        self._stop_event.set()
        self._wake_event.set()
        t = self._thread
        if t is not None:
            t.join(timeout=timeout)
            alive = t.is_alive()
            self._thread = None
            with self._lock:
                self.state = "disabled"
            return not alive
        with self._lock:
            self.state = "disabled"
        return True

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "state": self.state,
                "base_url": self.client.base_url,
                "consecutive_failures": self.consecutive_failures,
                "next_interval_s": self.last_interval_s,
                "snapshot": self.last_snapshot.to_dict() if self.last_snapshot else None,
            }
