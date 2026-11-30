"""M6 音频中枢 · 播放控制状态机（内核第一块）。

计划书 M6 DoD：「播歌可随时暂停/打断、不阻塞 UI；发布包不含曲库」。

本模块只描述**该播什么、什么时候抢占**，不碰音频设备、不 import 任何 TTS 库。

抢占语义（2026-11-30 拍板）：高优先级曲目抢占当前后，**被抢占的曲目按原优先级回到队列**，
提醒播完会自动续播原曲；只有队列已满且原曲优先级最低时才放弃回队。

抢占语义（2026-11-30 拍板）：高优先级曲目抢占当前后，**被抢占的曲目按原优先级回到队列**，
提醒播完会自动续播原曲；只有队列已满且原曲优先级最低时才放弃回队。
真正的播放由 worker 进程执行；这里保证调度决策是确定的、可断言的。
"""
from __future__ import annotations

from dataclasses import dataclass, field

STATE_IDLE = "idle"
STATE_PLAYING = "playing"
STATE_PAUSED = "paused"

ACTION_START = "start"
ACTION_QUEUED = "queued"
ACTION_PREEMPT = "preempt"
ACTION_REJECT = "reject"
ACTION_STOP = "stop"
ACTION_PAUSE = "pause"
ACTION_RESUME = "resume"
ACTION_NEXT = "next"

DEFAULT_QUEUE_LIMIT = 8


@dataclass(frozen=True)
class Track:
    track_id: str
    path: str
    priority: int = 0        # 数值越大越优先；提醒类可高于音乐

    def __post_init__(self) -> None:
        if not self.track_id or not self.path:
            raise ValueError("track_id 与 path 不能为空")


@dataclass(frozen=True)
class Event:
    action: str
    track: Track | None = None
    reason: str = ""


@dataclass
class PlaybackController:
    queue_limit: int = DEFAULT_QUEUE_LIMIT
    state: str = STATE_IDLE
    current: Track | None = None
    _queue: list[Track] = field(default_factory=list)

    # ---------- 查询 ----------
    @property
    def queue(self) -> list[Track]:
        return list(self._queue)

    @property
    def idle(self) -> bool:
        return self.state == STATE_IDLE

    # ---------- 提交 ----------
    def submit(self, track: Track) -> Event:
        """空闲则立刻播；比当前更高优先级则抢占；否则入队（满则拒绝）。"""
        if self.state == STATE_IDLE:
            self.current = track
            self.state = STATE_PLAYING
            return Event(ACTION_START, track, "空闲，立即播放")

        if self.current is not None and track.priority > self.current.priority:
            previous = self.current
            self.current = track
            self.state = STATE_PLAYING
            note = f"抢占 {previous.track_id}（优先级 {track.priority}>{previous.priority}）"
            if self._requeue(previous):
                note += f"，原曲已按优先级 {previous.priority} 回到队列"
            else:
                note += "，队列已满且原曲优先级最低，未能回队"
            return Event(ACTION_PREEMPT, track, note)

        if len(self._queue) >= self.queue_limit:
            return Event(ACTION_REJECT, track, f"队列已满（{self.queue_limit}）")

        self._enqueue(track)
        return Event(ACTION_QUEUED, track, f"入队，当前队列 {len(self._queue)}")

    # ---------- 入队 / 回队 ----------
    def _enqueue(self, track: Track) -> None:
        self._queue.append(track)
        self._queue.sort(key=lambda t: t.priority, reverse=True)   # 高优先级先出队

    def _requeue(self, track: Track) -> bool:
        """被抢占的曲目按**原优先级**回到队列。

        队列满时挤掉优先级最低的一项；若被抢占曲目本身就是最低优先级，则放弃回队
        （宁可丢它，也不为了塞它而丢掉更重要的待播项）。
        """
        if len(self._queue) < self.queue_limit:
            self._enqueue(track)
            return True
        lowest = min(self._queue, key=lambda t: t.priority)
        if lowest.priority < track.priority:
            self._queue.remove(lowest)
            self._enqueue(track)
            return True
        return False

    # ---------- 结束 / 打断 ----------
    def finish(self) -> Event:
        """当前曲目自然播完：从队列取下一首，或回到空闲。"""
        self.current = None
        if not self._queue:
            self.state = STATE_IDLE
            return Event(ACTION_STOP, None, "队列已空")
        nxt = self._queue.pop(0)
        self.current = nxt
        self.state = STATE_PLAYING
        return Event(ACTION_NEXT, nxt, "接续下一首")

    def interrupt(self, *, reason: str = "user") -> Event:
        """立即停止当前并清空队列（用户点急停 / 需要播语音提醒）。"""
        stopped = self.current
        self.current = None
        self._queue.clear()
        self.state = STATE_IDLE
        return Event(ACTION_STOP, stopped, f"打断：{reason}")

    # ---------- 暂停 / 继续 ----------
    def pause(self) -> Event:
        if self.state != STATE_PLAYING:
            return Event(ACTION_PAUSE, self.current, "当前不在播放，忽略")
        self.state = STATE_PAUSED
        return Event(ACTION_PAUSE, self.current, "已暂停")

    def resume(self) -> Event:
        if self.state != STATE_PAUSED:
            return Event(ACTION_RESUME, self.current, "当前未暂停，忽略")
        self.state = STATE_PLAYING
        return Event(ACTION_RESUME, self.current, "已继续")

    # ---------- 快照 ----------
    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "current": self.current.track_id if self.current else None,
            "queue": [t.track_id for t in self._queue],
        }
