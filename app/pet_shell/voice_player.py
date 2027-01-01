"""真小狗 0ms 快取 + 本地 F5-TTS 流式双线程抢播 + 低延迟内存播放 + 可选云端备用。

硬安全与隔离约束：
- 语音包位于外置 user_data/voices/profiles/小狗/（兼容旧 user_data/voices/小狗/），绝不进 repo/ 与发布包；
- 动态合成缓存严格写入外置 user_data/.voice_cache/phrase_lru/（LRU 淘汰，上限 200 MB），绝不写入打包临时目录或源码目录；
- 命中短句台词库或本地 LRU 缓存时走 0ms 直出低延迟通道；
- 流式对话输出时采用 Producer（后台合成）+ Consumer（低延迟内存播放）双线程流水线，首块 6–18 字遇标点即抢播，消除块间停顿；
- 收到新输入或停止指令时即时打断（Barge-in），立即中止当前播放并清空未合成/未播放旧块；
- F5 未就绪或报错时，**绝不播放 Windows 系统语音**，也不再播放与回复无关的固定音效；
  仅返回明确诊断信息，并把真实错误写入外置日志；
- 云端备用音色默认关闭；只有外置配置/环境变量显式开启且本地 F5 不可用时才会联网；
- 冷启动异步预热在后台守护线程执行，绝不阻塞主窗口与托盘渲染；仅记录非敏感耗时与命中率指标；
- 严格遵循静音开关。
"""
from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable, Mapping

from app.core.cloud_clone_tts import CloudCloneTTS
from app.core.contract import (
    CONTRACT_C_ACTIVE_FILENAME,
    CONTRACT_C_DEFAULT_PROFILE,
    CONTRACT_C_F5_DEGRADE_ORDER,
    CONTRACT_C_LRU_MAX_BYTES,
    CONTRACT_C_LRU_MAX_ENTRIES,
    CONTRACT_C_LRU_MIN_ENTRIES,
    CONTRACT_C_LRU_SUBDIR,
    CONTRACT_C_MANIFEST_FILENAME,
    CONTRACT_C_MANIFEST_LINES_KEY,
    CONTRACT_C_MANIFEST_TEXT_KEY,
    CONTRACT_C_PHRASE_ALIASES,
    CONTRACT_C_PROFILES_DIR,
    CONTRACT_C_VOICES_DIR,
    contract_normalize_phrase,
    contract_phrase_cache_filename,
)

_LOG = logging.getLogger("ppn.voice")

# 单一来源：app/core/contract 契约 C（短句归一化 / 高频别名 / 外置 LRU 缓存 / 降级链路）
DEFAULT_LRU_MAX_ENTRIES = CONTRACT_C_LRU_MAX_ENTRIES
DEFAULT_LRU_MAX_BYTES = CONTRACT_C_LRU_MAX_BYTES
HIGH_FREQ_PHRASE_ALIASES: Mapping[str, tuple[str, ...]] = CONTRACT_C_PHRASE_ALIASES
F5_DEGRADE_ORDER: tuple[str, ...] = CONTRACT_C_F5_DEGRADE_ORDER

DEFAULT_NFE_STEP = 12
ALLOWED_NFE_STEPS: tuple[int, ...] = (12, 16)
DEFAULT_SPEED = 1.15

STREAM_FIRST_MIN_CHARS = 6
STREAM_FIRST_MAX_CHARS = 18
STREAM_NEXT_MAX_CHARS = 28
_STREAM_HARD_PUNCT = frozenset("。！？!?；;…\n")
_STREAM_SOFT_PUNCT = frozenset("，,、：:")
_STREAM_ALL_PUNCT = _STREAM_HARD_PUNCT | _STREAM_SOFT_PUNCT
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]")
_BRACKET_TAG_RE = re.compile(r"\[[^\[\]\n]{1,24}\]")
_MD_INLINE_RE = re.compile(r"[`*_~#]+")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)

_F5_SYNTH_TIMEOUT_S = 90.0
_F5_HEALTH_TIMEOUT_S = 0.8
_F5_HEALTH_TTL_S = 1.5
_ORIG_URLOPEN = urllib.request.urlopen
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOCAL_VOICE_UNAVAILABLE_MESSAGE = (
    "本地小狗语音服务未启动，请点击「一键重启本地语音服务」；"
    "诊断日志见 user_data/logs/f5_server.log"
)


def _open_local_http(req: urllib.request.Request, timeout: float):
    """本机回环直连（绕开系统代理/VPN），同时兼容单元测试对 urlopen 的 monkeypatch。"""
    if urllib.request.urlopen is _ORIG_URLOPEN:
        return _LOOPBACK_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def normalize_phrase(text: Any) -> str:
    """标准化短句归一化键（委托契约 C 单源实现）。"""
    return contract_normalize_phrase(text)


def _phrase_cache_filename(norm_key: str) -> str:
    return contract_phrase_cache_filename(norm_key)


def clean_spoken_chunk(text: str) -> str:
    """将待合成文本清理为适合语音的自然口语短块。"""
    s = str(text or "")
    s = _BRACKET_TAG_RE.sub("", s)
    s = _URL_RE.sub("链接", s)
    s = _MD_INLINE_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _safe_split_pos(text: str, limit: int, extend_max: int = 6) -> int:
    n = len(text)
    if limit >= n:
        return n
    if limit <= 0:
        return 0
    if _ASCII_TOKEN_RE.match(text[limit - 1]) and _ASCII_TOKEN_RE.match(text[limit]):
        end = limit
        cap = min(n, limit + extend_max)
        while end < cap and _ASCII_TOKEN_RE.match(text[end]):
            end += 1
        return end
    return limit


class StreamSentenceChunker:
    """流式语音分块器：首块 6–18 字遇标点立即抢播，后续块按标点切分且单块 <= 28 字。"""

    def __init__(
        self,
        *,
        first_min: int = STREAM_FIRST_MIN_CHARS,
        first_max: int = STREAM_FIRST_MAX_CHARS,
        next_max: int = STREAM_NEXT_MAX_CHARS,
    ) -> None:
        self.first_min = max(4, int(first_min))
        self.first_max = max(self.first_min, int(first_max))
        self.next_max = max(12, int(next_max))
        self._buf = ""
        self._pending_pipe = False
        self._in_tag = False
        self._emitted_first = False

    def _emit(self, raw: str) -> str | None:
        cleaned = clean_spoken_chunk(raw)
        if not cleaned or all(ch in _STREAM_ALL_PUNCT or ch.isspace() for ch in cleaned):
            return None
        self._emitted_first = True
        return cleaned

    def push(self, delta: str) -> list[str]:
        """喂入一段 LLM 增量文本，返回本步已就绪可立刻合成的语块列表。"""
        out: list[str] = []
        if not delta:
            return out
        for ch in str(delta):
            # 识别千逐气泡分隔符 `||` 作为自然句界
            if ch == "|":
                if self._pending_pipe:
                    self._pending_pipe = False
                    chunk = self._emit(self._buf)
                    self._buf = ""
                    if chunk:
                        out.append(chunk)
                else:
                    self._pending_pipe = True
                continue
            if self._pending_pipe:
                self._buf += "|"
                self._pending_pipe = False

            if ch == "[":
                self._in_tag = True
                continue
            if self._in_tag:
                if ch == "]":
                    self._in_tag = False
                continue

            self._buf += ch
            plain = self._buf.strip()
            plen = len(plain)
            if not plen:
                continue

            if not self._emitted_first:
                # 首块：达到 6 字后遇标点（，。！？；、等）立即切出抢播；达 18 字无标点硬切
                if ch in _STREAM_ALL_PUNCT and plen >= self.first_min:
                    chunk = self._emit(self._buf)
                    self._buf = ""
                    if chunk:
                        out.append(chunk)
                elif plen >= self.first_max:
                    cut = _safe_split_pos(self._buf, self.first_max)
                    head, tail = self._buf[:cut], self._buf[cut:]
                    chunk = self._emit(head)
                    self._buf = tail
                    if chunk:
                        out.append(chunk)
            else:
                # 后续块：遇句末标点直接切出；遇逗号/顿号且达 12 字切出；达 28 字硬切
                if ch in _STREAM_HARD_PUNCT and plen >= 2:
                    chunk = self._emit(self._buf)
                    self._buf = ""
                    if chunk:
                        out.append(chunk)
                elif ch in _STREAM_SOFT_PUNCT and plen >= 12:
                    chunk = self._emit(self._buf)
                    self._buf = ""
                    if chunk:
                        out.append(chunk)
                elif plen >= self.next_max:
                    # 优先回溯到最近的标点切分，保持语调自然
                    punct_idx = -1
                    for idx in range(min(len(self._buf), self.next_max) - 1, 5, -1):
                        if self._buf[idx] in _STREAM_ALL_PUNCT:
                            punct_idx = idx + 1
                            break
                    cut = punct_idx if punct_idx > 0 else _safe_split_pos(self._buf, self.next_max)
                    head, tail = self._buf[:cut], self._buf[cut:]
                    chunk = self._emit(head)
                    self._buf = tail
                    if chunk:
                        out.append(chunk)
        return out

    def flush(self) -> list[str]:
        """结束流时冲刷剩余文本。"""
        out: list[str] = []
        if self._pending_pipe:
            self._pending_pipe = False
        while self._buf.strip():
            limit = self.first_max if not self._emitted_first else self.next_max
            if len(self._buf.strip()) <= limit:
                chunk = self._emit(self._buf)
                self._buf = ""
                if chunk:
                    out.append(chunk)
                break
            cut = _safe_split_pos(self._buf, limit)
            head, tail = self._buf[:cut], self._buf[cut:]
            chunk = self._emit(head)
            self._buf = tail
            if chunk:
                out.append(chunk)
        return out


def split_speech_chunks(text: str) -> list[str]:
    """将完整回复切分为首块抢播 + 后续自然标点块。"""
    chunker = StreamSentenceChunker()
    chunks = chunker.push(str(text or ""))
    chunks.extend(chunker.flush())
    return chunks


def wav_bytes_duration(wav_bytes: bytes) -> float:
    """从内存 WAV 字节精确计算播放时长（秒）。"""
    if not wav_bytes or len(wav_bytes) < 44:
        return 0.0
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            return (float(frames) / float(rate)) if rate > 0 else 0.0
    except Exception:
        return 0.0


class _WinMMWaveOutPlayer:
    """Windows WinMM 持久设备句柄内存播放器：零磁盘中转、事件驱动无轮询、毫秒级 Barge-in。"""

    WAVE_MAPPER = 0xFFFFFFFF
    CALLBACK_EVENT = 0x00050000
    WHDR_DONE = 0x00000001
    WAIT_OBJECT_0 = 0x00000000

    class _WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_uint),
            ("nAvgBytesPerSec", ctypes.c_uint),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    class _WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", ctypes.c_uint),
            ("dwBytesRecorded", ctypes.c_uint),
            ("dwUser", ctypes.c_void_p),
            ("dwFlags", ctypes.c_uint),
            ("dwLoops", ctypes.c_uint),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_void_p),
        ]

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hwo: ctypes.c_void_p | None = None
        self._fmt: tuple[int, int, int] | None = None
        self._event: Any = None
        self._winmm: Any = None
        self._kernel32: Any = None
        if sys.platform == "win32":
            try:
                self._winmm = ctypes.WinDLL("winmm")
                self._kernel32 = ctypes.WinDLL("kernel32")
                self._event = self._kernel32.CreateEventW(None, False, False, None)
            except Exception:
                self._winmm = None
                self._kernel32 = None
                self._event = None

    @property
    def available(self) -> bool:
        return bool(self._winmm is not None and self._kernel32 is not None and self._event)

    def _ensure_device(self, channels: int, sample_rate: int, bits: int) -> ctypes.c_void_p | None:
        if not self.available:
            return None
        fmt = (channels, sample_rate, bits)
        if self._hwo is not None and self._fmt == fmt:
            return self._hwo
        self._close_device_locked()
        block_align = channels * (bits // 8)
        avg_bytes = sample_rate * block_align
        wfx = self._WAVEFORMATEX(1, channels, sample_rate, avg_bytes, block_align, bits, 0)
        hwo = ctypes.c_void_p()
        rc = self._winmm.waveOutOpen(
            ctypes.byref(hwo),
            self.WAVE_MAPPER,
            ctypes.byref(wfx),
            self._event,
            0,
            self.CALLBACK_EVENT,
        )
        if rc != 0:
            return None
        self._hwo = hwo
        self._fmt = fmt
        return self._hwo

    def _close_device_locked(self) -> None:
        if self._hwo is not None and self._winmm is not None:
            try:
                self._winmm.waveOutReset(self._hwo)
                self._winmm.waveOutClose(self._hwo)
            except Exception:
                pass
        self._hwo = None
        self._fmt = None

    def stop(self) -> None:
        """即时打断当前内存音频输出（不阻塞，通常 < 5ms）。"""
        hwo = self._hwo
        if hwo is not None and self._winmm is not None:
            try:
                self._winmm.waveOutReset(hwo)
            except Exception:
                pass
        if self._event and self._kernel32 is not None:
            try:
                self._kernel32.SetEvent(self._event)
            except Exception:
                pass

    def play_wav_bytes(
        self,
        wav_bytes: bytes,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """从内存直接播放 PCM WAV；事件驱动等待完成，cancel_event 触发或 stop() 时立刻中止。"""
        if not self.available or not wav_bytes or len(wav_bytes) < 44:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                channels = wf.getnchannels()
                sample_rate = wf.getframerate()
                sampwidth = wf.getsampwidth()
                pcm = wf.readframes(wf.getnframes())
        except Exception:
            return False
        if not pcm or channels <= 0 or sample_rate <= 0 or sampwidth not in (1, 2, 3, 4):
            return False

        bits = sampwidth * 8
        buf = ctypes.create_string_buffer(pcm, len(pcm))
        hdr = self._WAVEHDR(
            ctypes.cast(buf, ctypes.c_char_p),
            len(pcm),
            0,
            0,
            0,
            0,
            0,
            0,
        )

        with self._lock:
            hwo = self._ensure_device(channels, sample_rate, bits)
            if hwo is None:
                return False
            self._kernel32.ResetEvent(self._event)
            rc_prep = self._winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if rc_prep != 0:
                return False
            rc_write = self._winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if rc_write != 0:
                self._winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                return False

        try:
            while not (hdr.dwFlags & self.WHDR_DONE):
                if cancel_event is not None and cancel_event.is_set():
                    self.stop()
                    break
                # 事件驱动阻塞（播放结束或 waveOutReset 会立刻唤醒，无忙等）
                self._kernel32.WaitForSingleObject(self._event, 80)
        finally:
            with self._lock:
                if self._hwo is not None:
                    try:
                        self._winmm.waveOutUnprepareHeader(
                            self._hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)
                        )
                    except Exception:
                        pass
        return True

    def close(self) -> None:
        with self._lock:
            self._close_device_locked()
            if self._event and self._kernel32 is not None:
                try:
                    self._kernel32.CloseHandle(self._event)
                except Exception:
                    pass
                self._event = None


class VoiceStreamSession:
    """单轮对话的双线程语音抢播流水线（Producer 合成 + Consumer 内存播放 + 即时打断）。"""

    def __init__(
        self,
        player: "VoicePlayer",
        gen: int,
        *,
        synthesize_fn: Callable[[str], bytes | None] | None = None,
        play_fn: Callable[[bytes, threading.Event], bool] | None = None,
        on_chunk_start: Callable[[int, str, float], None] | None = None,
    ) -> None:
        self._player = player
        self.gen = int(gen)
        self._synthesize_fn = synthesize_fn
        self._play_fn = play_fn
        self._on_chunk_start = on_chunk_start
        self.chunker = StreamSentenceChunker()
        self.cancel_event = threading.Event()
        self._synth_q: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._play_q: queue.Queue[tuple[int, str, bytes | None, str] | None] = queue.Queue(maxsize=4)
        self._next_idx = 0
        self._finished = False
        self._enqueued_chunks: list[str] = []
        self._lock = threading.Lock()

        # 实时测速指标（端到端 TTFA 与块间停顿）
        self.started_at = time.perf_counter()
        self.first_audio_at: float | None = None
        self.chunk_events: list[dict[str, Any]] = []
        self._last_chunk_end_at: float | None = None

        self._producer = threading.Thread(
            target=self._producer_loop, name=f"ppn-voice-prod-{self.gen}", daemon=True
        )
        self._consumer = threading.Thread(
            target=self._consumer_loop, name=f"ppn-voice-cons-{self.gen}", daemon=True
        )
        self._producer.start()
        self._consumer.start()

    def _is_active(self) -> bool:
        return (
            not self.cancel_event.is_set()
            and not self._player.muted
            and self._player._stream_gen == self.gen
        )

    def push_text_delta(self, delta: str) -> list[str]:
        """接收 LLM 流式 token，达到切块条件立即送入合成队列。"""
        if not self._is_active() or self._finished:
            return []
        emitted = self.chunker.push(delta)
        for ch in emitted:
            self.push_chunk(ch)
        return emitted

    def push_chunk(self, chunk: str) -> bool:
        """直接送入一个待合成/播报的语块。"""
        cleaned = clean_spoken_chunk(chunk)
        if not cleaned or not self._is_active() or self._finished:
            return False
        with self._lock:
            idx = self._next_idx
            self._next_idx += 1
            self._enqueued_chunks.append(cleaned)
        self._synth_q.put((idx, cleaned))
        return True

    def finish(self) -> list[str]:
        """结束文本流，冲刷尾部剩余文本并通知流水线收尾。"""
        with self._lock:
            if self._finished:
                return []
            self._finished = True
        tail = self.chunker.flush()
        for ch in tail:
            if not self._is_active():
                break
            with self._lock:
                idx = self._next_idx
                self._next_idx += 1
                self._enqueued_chunks.append(ch)
            self._synth_q.put((idx, ch))
        self._synth_q.put(None)
        return tail

    def cancel(self) -> None:
        """即时打断（Barge-in）：立刻清空未合成与未播放队列并中止当前播放。"""
        self.cancel_event.set()
        self._finished = True
        while True:
            try:
                self._synth_q.get_nowait()
            except queue.Empty:
                break
        while True:
            try:
                self._play_q.get_nowait()
            except queue.Empty:
                break
        self._synth_q.put(None)
        try:
            self._play_q.put_nowait(None)
        except queue.Full:
            pass

    def _put_play_item(self, item: tuple[int, str, bytes | None, str] | None) -> None:
        while not self.cancel_event.is_set() and self._player._stream_gen == self.gen:
            try:
                self._play_q.put(item, timeout=0.05)
                return
            except queue.Full:
                continue
        if item is None:
            try:
                self._play_q.put_nowait(None)
            except queue.Full:
                pass

    def _producer_loop(self) -> None:
        try:
            while True:
                item = self._synth_q.get()
                if item is None or not self._is_active():
                    break
                idx, text = item
                wav_bytes: bytes | None = None
                hit_kind = "miss"

                wav_path, kind = self._player.lookup_cached_wav(text)
                if wav_path is not None:
                    try:
                        wav_bytes = wav_path.read_bytes()
                        hit_kind = kind
                        with self._player._lock:
                            if kind == "phrase_bank":
                                self._player._metrics["bank_hits"] += 1
                            else:
                                self._player._metrics["lru_hits"] += 1
                            self._player._metrics["last_hit_kind"] = kind
                    except OSError:
                        wav_bytes = None

                if wav_bytes is None and self._is_active():
                    with self._player._lock:
                        self._player._metrics["misses"] += 1
                    synth_fn = self._synthesize_fn or self._player._resolve_synth_fn()
                    if synth_fn is not None:
                        try:
                            wav_bytes = synth_fn(text)
                            if wav_bytes and len(wav_bytes) >= 44:
                                hit_kind = "f5_tts"
                                self._player.store_cached_wav(text, wav_bytes)
                        except Exception as exc:  # noqa: BLE001
                            _LOG.warning("[voice] stream_synth_failed idx=%d err=%s", idx, type(exc).__name__)
                            wav_bytes = None
                    if not wav_bytes:
                        self._player._record_unavailable(LOCAL_VOICE_UNAVAILABLE_MESSAGE)

                if not self._is_active():
                    break
                if wav_bytes:
                    self._put_play_item((idx, text, wav_bytes, hit_kind))
        finally:
            self._put_play_item(None)

    def _consumer_loop(self) -> None:
        while True:
            item = self._play_q.get()
            if item is None or not self._is_active():
                break
            idx, text, wav_bytes, hit_kind = item
            if not wav_bytes or not self._is_active():
                continue

            now = time.perf_counter()
            gap_ms = (
                round((now - self._last_chunk_end_at) * 1000.0, 2)
                if self._last_chunk_end_at is not None
                else 0.0
            )
            if self.first_audio_at is None:
                self.first_audio_at = now
            ttfa_ms = round((now - self.started_at) * 1000.0, 2)
            if self._on_chunk_start is not None:
                try:
                    self._on_chunk_start(idx, text, ttfa_ms)
                except Exception:  # noqa: BLE001
                    pass

            if self._play_fn is not None:
                played = bool(self._play_fn(wav_bytes, self.cancel_event))
            else:
                played = self._player._play_wav_bytes_sync(wav_bytes, self.cancel_event)

            end_at = time.perf_counter()
            self._last_chunk_end_at = end_at
            self.chunk_events.append(
                {
                    "idx": idx,
                    "chars": len(text),
                    "hit_kind": hit_kind,
                    "played": played,
                    "start_ms": ttfa_ms,
                    "play_ms": round((end_at - now) * 1000.0, 2),
                    "gap_from_prev_ms": gap_ms,
                }
            )

    @property
    def enqueued_count(self) -> int:
        with self._lock:
            return len(self._enqueued_chunks)

    def wait(self, timeout: float | None = 30.0) -> bool:
        self._producer.join(timeout=timeout)
        self._consumer.join(timeout=timeout)
        return not (self._producer.is_alive() or self._consumer.is_alive())

    def stats(self) -> dict[str, Any]:
        ttfa_ms = (
            round((self.first_audio_at - self.started_at) * 1000.0, 2)
            if self.first_audio_at is not None
            else None
        )
        gaps = [ev["gap_from_prev_ms"] for ev in self.chunk_events[1:]]
        return {
            "gen": self.gen,
            "cancelled": self.cancel_event.is_set(),
            "enqueued_chunks": self.enqueued_count,
            "played_chunks": len(self.chunk_events),
            "ttfa_ms": ttfa_ms,
            "inter_chunk_gaps_ms": gaps,
            "events": list(self.chunk_events),
        }


class VoicePlayer:
    """读取外置语音包 manifest.json + 外置 LRU 缓存，支持 0ms 直出、流式双线程抢播与即时打断。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        profile_name: str = CONTRACT_C_DEFAULT_PROFILE,
        muted: bool = False,
        lru_max_entries: int = DEFAULT_LRU_MAX_ENTRIES,
        lru_max_bytes: int = DEFAULT_LRU_MAX_BYTES,
        nfe_step: int = DEFAULT_NFE_STEP,
        speed: float = DEFAULT_SPEED,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.profile_name = str(profile_name or CONTRACT_C_DEFAULT_PROFILE)
        self.voice_dir = self._resolve_voice_dir()
        self.lru_dir = self.data_dir / CONTRACT_C_LRU_SUBDIR
        self.lru_max_entries = max(CONTRACT_C_LRU_MIN_ENTRIES, int(lru_max_entries))
        self.lru_max_bytes = max(1024 * 1024, int(lru_max_bytes))
        self.muted = bool(muted)
        self.nfe_step = self._normalize_nfe_step(nfe_step)
        self.speed = max(0.6, min(2.0, float(speed or DEFAULT_SPEED)))
        self.texts: dict[str, Path] = {}
        self.lines: dict[str, list[Path]] = {}
        self.chat_wav: Path | None = None
        self._click_idx: int = 0
        self._last_played: str = ""
        self._lock = threading.RLock()
        self._srv_ready_cache: tuple[float, bool] = (0.0, False)
        self._wave_player = _WinMMWaveOutPlayer()
        self._stream_gen: int = 0
        self._active_stream: VoiceStreamSession | None = None
        self.cloud = CloudCloneTTS(
            settings_provider=self._cloud_settings,
            cache_dir=self.data_dir / ".voice_cache" / "cloud_tts",
            logger=_LOG,
        )

        # 非敏感性能与命中率指标（绝不记录任何原文文本或绝对路径）
        self._metrics: dict[str, Any] = {
            "bank_hits": 0,
            "lru_hits": 0,
            "f5_hits": 0,
            "cloud_hits": 0,
            "unavailable_hits": 0,
            "misses": 0,
            "barge_ins": 0,
            "last_hit_kind": "none",
            "last_error": "",
            "warmup_state": "idle",
            "warmup_ms": None,
            "warmup_fallback": False,
        }
        self._warmup_thread: threading.Thread | None = None
        self.reload()

    @staticmethod
    def _normalize_nfe_step(nfe_step: Any) -> int:
        try:
            val = int(nfe_step)
        except (TypeError, ValueError):
            return DEFAULT_NFE_STEP
        return val if val in ALLOWED_NFE_STEPS else (16 if val >= 15 else 12)

    def set_nfe_step(self, nfe_step: int) -> int:
        with self._lock:
            self.nfe_step = self._normalize_nfe_step(nfe_step)
            return self.nfe_step

    def set_speed(self, speed: float) -> float:
        with self._lock:
            self.speed = max(0.6, min(2.0, float(speed or DEFAULT_SPEED)))
            return self.speed

    def _resolve_voice_dir(self) -> Path:
        """优先读取 voices/active.json -> profiles/<id>/，其次 profiles/<name>/，最后兼容 voices/<name>/。"""
        vroot = self.data_dir / CONTRACT_C_VOICES_DIR
        active_id = self.profile_name
        active_file = vroot / CONTRACT_C_ACTIVE_FILENAME
        if active_file.is_file():
            try:
                data = json.loads(active_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and str(data.get("id") or "").strip():
                    active_id = str(data["id"]).strip()
            except (OSError, ValueError):
                pass
        for cand in (
            vroot / CONTRACT_C_PROFILES_DIR / active_id,
            vroot / CONTRACT_C_PROFILES_DIR / self.profile_name,
            vroot / active_id,
            vroot / self.profile_name,
        ):
            if (cand / CONTRACT_C_MANIFEST_FILENAME).is_file() or cand.is_dir():
                return cand
        return vroot / CONTRACT_C_PROFILES_DIR / self.profile_name

    def reload(self) -> None:
        with self._lock:
            self.voice_dir = self._resolve_voice_dir()
            self.texts.clear()
            self.lines.clear()
            self.chat_wav = None
            if not self.voice_dir.is_dir():
                return
            chat_cand = self.voice_dir / "chat.wav"
            if chat_cand.is_file():
                self.chat_wav = chat_cand
            manifest = self.voice_dir / CONTRACT_C_MANIFEST_FILENAME
            if not manifest.is_file():
                return
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(data, dict):
                return
            raw_texts = data.get(CONTRACT_C_MANIFEST_TEXT_KEY)
            if isinstance(raw_texts, dict):
                for phrase, filename in raw_texts.items():
                    if not isinstance(phrase, str) or not isinstance(filename, str):
                        continue
                    wav = self.voice_dir / filename
                    if wav.is_file():
                        norm = normalize_phrase(phrase)
                        if norm:
                            self.texts[norm] = wav
            raw_lines = data.get(CONTRACT_C_MANIFEST_LINES_KEY)
            if isinstance(raw_lines, dict):
                for bucket, items in raw_lines.items():
                    if not isinstance(bucket, str) or not isinstance(items, list):
                        continue
                    valid_wavs: list[Path] = []
                    for fn in items:
                        if not isinstance(fn, str):
                            continue
                        wav = self.voice_dir / fn
                        if wav.is_file() and wav not in valid_wavs:
                            valid_wavs.append(wav)
                    if valid_wavs:
                        self.lines[bucket.strip().lower()] = valid_wavs

    def set_muted(self, muted: bool) -> None:
        self.muted = bool(muted)
        if self.muted:
            self.interrupt()

    def interrupt(self) -> int:
        """即时打断（Barge-in）：立即停止当前音频并清空未合成/未播放队列。"""
        with self._lock:
            self._stream_gen += 1
            gen = self._stream_gen
            prev = self._active_stream
            self._active_stream = None
            if prev is not None:
                self._metrics["barge_ins"] += 1
        if prev is not None:
            prev.cancel()
        self._wave_player.stop()
        if sys.platform == "win32":
            try:
                import winsound

                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:  # noqa: BLE001
                pass
        return gen

    def stop_speaking(self) -> dict[str, Any]:
        """用户点击停止或新一轮对话开始时调用的即时打断接口。"""
        gen = self.interrupt()
        return {"ok": True, "interrupted": True, "gen": gen}

    def start_stream_session(
        self,
        *,
        synthesize_fn: Callable[[str], bytes | None] | None = None,
        play_fn: Callable[[bytes, threading.Event], bool] | None = None,
        on_chunk_start: Callable[[int, str, float], None] | None = None,
    ) -> VoiceStreamSession:
        """启动一轮新的流式语音抢播会话（自动打断上一轮旧播报）。"""
        gen = self.interrupt()
        sess = VoiceStreamSession(
            self,
            gen,
            synthesize_fn=synthesize_fn,
            play_fn=play_fn,
            on_chunk_start=on_chunk_start,
        )
        with self._lock:
            self._active_stream = sess
        return sess

    def can_stream_synthesize(self) -> bool:
        """当前是否具备本地 F5 就绪或云端备用合成能力。"""
        if self.muted:
            return False
        if self._f5_url() and self._f5_health_ready():
            return True
        return bool(self.cloud.enabled and self.cloud.configured)

    def _cloud_settings(self) -> dict[str, Any]:
        """合并 Next config.json 的 voice.cloud 与旧版 v2_config.json 的 cloud_tts_*。"""
        merged: dict[str, Any] = {}
        next_cfg = self.data_dir / "config.json"
        try:
            if next_cfg.is_file():
                data = json.loads(next_cfg.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cloud = (data.get("voice") or {}).get("cloud")
                    if isinstance(cloud, dict):
                        merged.update(cloud)
        except (OSError, ValueError):
            pass
        v2_cfg = self.data_dir / "v29_data" / "v2_config.json"
        try:
            if v2_cfg.is_file():
                data = json.loads(v2_cfg.read_text(encoding="utf-8"))
                if isinstance(data, dict) and any(
                    str(k).startswith("cloud_tts_") for k in data
                ):
                    merged.update(
                        {
                            "enabled": bool(data.get("cloud_tts_enabled", False)),
                            "provider": str(data.get("cloud_tts_provider") or "siliconflow"),
                            "voice": str(data.get("cloud_tts_voice") or ""),
                            "reference_id": str(data.get("cloud_tts_reference_id") or ""),
                            "model": str(data.get("cloud_tts_model") or ""),
                        }
                    )
        except (OSError, ValueError):
            pass
        return {"cloud_tts": merged}

    def _match_phrase_bank(self, text: str) -> Path | None:
        """按归一化键 + 高频交互别名映射匹配外置语音包短句。"""
        norm = normalize_phrase(text)
        if not norm or not self.texts:
            return None
        direct = self.texts.get(norm)
        if direct is not None and direct.is_file():
            return direct
        aliases = HIGH_FREQ_PHRASE_ALIASES.get(norm)
        if aliases:
            for cand in aliases:
                hit = self.texts.get(normalize_phrase(cand))
                if hit is not None and hit.is_file():
                    return hit
        if 2 <= len(norm) <= 8:
            for key, wav in self.texts.items():
                if len(key) >= 2 and abs(len(norm) - len(key)) <= 2:
                    if norm.startswith(key) or key.startswith(norm):
                        if wav.is_file():
                            return wav
        return None

    def match(self, bubbles: list[str] | str) -> Path | None:
        """按气泡优先顺序匹配 manifest.json -> texts 或高频短句别名，返回首个命中的 wav 路径。"""
        candidates = [bubbles] if isinstance(bubbles, str) else list(bubbles)
        for seg in candidates:
            hit = self._match_phrase_bank(str(seg or ""))
            if hit is not None:
                return hit
        return None

    def lookup_cached_wav(self, text: str) -> tuple[Path | None, str]:
        """查询 0ms 本地直出通道：1) 高频短句台词库；2) 外置 LRU 缓存目录。"""
        norm = normalize_phrase(text)
        if not norm:
            return None, "empty"
        bank_hit = self._match_phrase_bank(norm)
        if bank_hit is not None:
            return bank_hit, "phrase_bank"
        lru_file = self.lru_dir / _phrase_cache_filename(norm)
        if lru_file.is_file():
            try:
                os.utime(lru_file, None)
            except OSError:
                pass
            return lru_file, "lru_cache"
        return None, "miss"

    def store_cached_wav(self, text: str, wav_bytes: bytes) -> Path | None:
        """写入外置 LRU（条目数 + 200 MB 双上限淘汰）。"""
        norm = normalize_phrase(text)
        if not norm or not wav_bytes or len(wav_bytes) < 44:
            return None
        if wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
            return None
        with self._lock:
            try:
                self.lru_dir.mkdir(parents=True, exist_ok=True)
                target = self.lru_dir / _phrase_cache_filename(norm)
                tmp = target.with_suffix(".tmp")
                tmp.write_bytes(wav_bytes)
                tmp.replace(target)
                files = sorted(self.lru_dir.glob("lru_*.wav"), key=lambda p: p.stat().st_mtime)
                total = sum(p.stat().st_size for p in files)
                while files and (len(files) > self.lru_max_entries or total > self.lru_max_bytes):
                    stale = files.pop(0)
                    try:
                        total -= stale.stat().st_size
                    except OSError:
                        pass
                    stale.unlink(missing_ok=True)
                return target if target.is_file() else None
            except OSError:
                return None

    def _play_wav_bytes_sync(
        self,
        wav_bytes: bytes,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """低延迟内存播放（优先 WinMM 持久设备句柄，失败退回 winsound 内存模式）。"""
        if not wav_bytes or len(wav_bytes) < 44:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        if self._wave_player.available:
            if self._wave_player.play_wav_bytes(wav_bytes, cancel_event=cancel_event):
                return True
        if sys.platform == "win32":
            try:
                import winsound

                winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
                return True
            except Exception:  # noqa: BLE001
                return False
        return True

    def _play_wav_async(self, wav: Path) -> bool:
        if sys.platform == "win32":
            try:
                import winsound

                winsound.PlaySound(
                    str(wav),
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                )
            except Exception:  # noqa: BLE001 - 音频设备异常绝不中断交互
                return False
        self._last_played = wav.name
        return True

    @staticmethod
    def _f5_url() -> str:
        return (os.environ.get("VOICE_TTS_URL") or "").strip()

    def _f5_health_ready(self) -> bool:
        """快速探活本地 F5 /health（1.5s TTL），未就绪时立刻返回诊断而不是傻等超时。"""
        url = self._f5_url()
        if not url:
            return False
        now = time.monotonic()
        cached_at, cached = self._srv_ready_cache
        if now - cached_at < _F5_HEALTH_TTL_S:
            return bool(cached)
        try:
            parts = urllib.parse.urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            return False
        if host not in ("127.0.0.1", "localhost"):
            self._srv_ready_cache = (now, True)
            return True
        base = url.split("/v1/")[0].split("/tts")[0]
        ok = False
        try:
            req = urllib.request.Request(base + "/health", method="GET")
            with _open_local_http(req, timeout=_F5_HEALTH_TIMEOUT_S) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            ok = bool(data.get("ready"))
        except (OSError, ValueError, urllib.error.URLError):
            ok = False
        self._srv_ready_cache = (now, ok)
        return ok

    def synthesize_local_f5(self, text: str) -> bytes | None:
        """调用配置的本地 F5-TTS 端点，返回真实 WAV bytes；失败仅记录非敏感原因。"""
        url = self._f5_url()
        clean = str(text or "").strip()
        if not url or not clean:
            return None
        payload = {
            "model": (os.environ.get("VOICE_TTS_MODEL") or "f5").strip(),
            "voice": (os.environ.get("VOICE_TTS_VOICE") or "小狗").strip(),
            "input": clean[:200],
            "response_format": "wav",
            "nfe_step": int(self.nfe_step),
            "speed": float(self.speed),
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        key = (os.environ.get("VOICE_TTS_KEY") or "").strip()
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        try:
            with _open_local_http(req, timeout=_F5_SYNTH_TIMEOUT_S) as resp:
                raw = resp.read()
            if len(raw) >= 44 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
                with self._lock:
                    self._metrics["f5_hits"] += 1
                return raw
        except (OSError, ValueError, urllib.error.URLError):
            _LOG.warning("[voice] f5_synth_unavailable url_configured=%s", bool(url))
        return None

    def _cloud_synth(self, text: str) -> bytes | None:
        cfg = self.cloud.config()
        if not cfg.enabled or not cfg.configured:
            return None
        raw = self.cloud.synthesize(text, cfg=cfg)
        if raw:
            with self._lock:
                self._metrics["cloud_hits"] += 1
        return raw

    def _synth_local_then_cloud(self, text: str) -> bytes | None:
        raw = self.synthesize_local_f5(text)
        if raw:
            return raw
        return self._cloud_synth(text)

    def _resolve_synth_fn(self) -> Callable[[str], bytes | None] | None:
        f5_configured = bool(self._f5_url())
        cloud_ready = bool(self.cloud.enabled and self.cloud.configured)
        if f5_configured and not self._f5_health_ready():
            return self._cloud_synth if cloud_ready else None
        if f5_configured or cloud_ready:
            return self._synth_local_then_cloud
        return None

    def _record_unavailable(self, reason: str) -> None:
        with self._lock:
            self._metrics["unavailable_hits"] += 1
            self._metrics["last_hit_kind"] = "unavailable"
            self._metrics["last_error"] = reason
        _LOG.warning("[voice] unavailable reason=%s", reason)

    def _unavailable_result(self, reason: str = LOCAL_VOICE_UNAVAILABLE_MESSAGE) -> dict[str, Any]:
        self._record_unavailable(reason)
        return {
            "ok": False,
            "played": False,
            "muted": False,
            "hit_kind": "unavailable",
            "engine": "unavailable",
            "file": "",
            "message": reason,
        }

    def play_for_reply(self, bubbles: list[str] | str) -> str | None:
        """当前回复先走 0ms 快取；多句未命中走双线程分块抢播，单句走本地 F5 / 云端备用。"""
        if self.muted:
            return None
        self.interrupt()
        candidates = [bubbles] if isinstance(bubbles, str) else list(bubbles)
        text = "，".join(str(seg or "").strip() for seg in candidates if str(seg or "").strip())
        if not text:
            return None
        text = text[:240]
        wav, kind = self.lookup_cached_wav(text)
        if wav is not None and self._play_wav_async(wav):
            with self._lock:
                if kind == "phrase_bank":
                    self._metrics["bank_hits"] += 1
                elif kind == "lru_cache":
                    self._metrics["lru_hits"] += 1
                self._metrics["last_hit_kind"] = kind
            _LOG.info("[voice] phrase_hit kind=%s file=%s", kind, wav.name)
            return wav.name

        chunks = split_speech_chunks(text)
        if len(chunks) >= 2 and self._resolve_synth_fn() is not None:
            sess = self.start_stream_session()
            for ch in chunks:
                sess.push_chunk(ch)
            sess.finish()
            return "stream_pipeline"

        res = self.play_or_synthesize(text)
        played_name = str(res.get("file") or "")
        if played_name:
            return played_name
        return str(res.get("hit_kind") or "") if res.get("ok") else None

    def play_or_synthesize(
        self,
        text: str,
        *,
        synthesize_fn: Callable[[str], bytes | None] | None = None,
        degrade_to_click: bool = False,
    ) -> dict[str, Any]:
        """统一发声入口：0ms 快取 -> 本地 F5 异步合成写 LRU -> 云端备用（默认关闭）-> 诊断。

        ``degrade_to_click`` 仅为旧调用方兼容保留；任何情况下都不会再播放系统语音或固定音效。
        """
        if self.muted:
            return {"ok": True, "played": False, "muted": True, "hit_kind": "muted", "file": ""}
        t0 = time.perf_counter()
        wav, kind = self.lookup_cached_wav(text)
        if wav is not None:
            played = self._play_wav_async(wav)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self._lock:
                if kind == "phrase_bank":
                    self._metrics["bank_hits"] += 1
                else:
                    self._metrics["lru_hits"] += 1
                self._metrics["last_hit_kind"] = kind
            _LOG.info("[ag7-voice] direct_play kind=%s file=%s latency_ms=%.2f", kind, wav.name, elapsed_ms)
            return {
                "ok": played,
                "played": played,
                "muted": False,
                "hit_kind": kind,
                "engine": "phrase_bank" if kind == "phrase_bank" else "lru_cache",
                "file": wav.name if played else "",
                "latency_ms": elapsed_ms,
            }

        with self._lock:
            self._metrics["misses"] += 1
            self._metrics["last_hit_kind"] = "miss"

        synth = synthesize_fn if synthesize_fn is not None else self._resolve_synth_fn()
        if synth is None:
            return self._unavailable_result()

        my_gen = self._stream_gen

        def _bg_synth() -> None:
            try:
                raw = synth(text)
                if raw:
                    saved = self.store_cached_wav(text, raw)
                    if saved is not None and not self.muted and self._stream_gen == my_gen:
                        self._play_wav_async(saved)
                        _LOG.info("[voice] async_synth_cached file=%s", saved.name)
                        return
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("[voice] async_synth_failed err=%s", type(exc).__name__)
            self._record_unavailable(LOCAL_VOICE_UNAVAILABLE_MESSAGE)

        threading.Thread(target=_bg_synth, name="ppn-voice-synth", daemon=True).start()
        return {
            "ok": True,
            "played": False,
            "async": True,
            "muted": False,
            "hit_kind": "async_synth",
            "engine": "f5_tts",
            "file": "",
        }

    def start_async_warmup(self, warmup_fn: Callable[[], bool]) -> threading.Thread:
        """冷启动后台低优先级异步预热：绝不阻塞主窗口与托盘渲染，失败自动回退离线短句包。"""
        with self._lock:
            if self._warmup_thread is not None and self._warmup_thread.is_alive():
                return self._warmup_thread
            self._metrics["warmup_state"] = "warming"
            self._metrics["warmup_fallback"] = False

        def _worker() -> None:
            t0 = time.perf_counter()
            ok = False
            try:
                ok = bool(warmup_fn())
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("[ag7-voice] warmup_fallback err=%s", type(exc).__name__)
                ok = False
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self._lock:
                self._metrics["warmup_ms"] = elapsed_ms
                self._metrics["warmup_state"] = "ready" if ok else "fallback"
                self._metrics["warmup_fallback"] = not ok
            _LOG.info(
                "[ag7-voice] warmup_done state=%s elapsed_ms=%.2f fallback=%s",
                "ready" if ok else "fallback",
                elapsed_ms,
                not ok,
            )

        t = threading.Thread(target=_worker, name="ppn-voice-warmup", daemon=True)
        with self._lock:
            self._warmup_thread = t
        t.start()
        return t

    def _click_pool(self, bucket: str = "click") -> list[Path]:
        """构造点小狗/快捷语音轮播池：优先 lines[bucket] + lines.click + lines.greet，仅当全空时兜底其他短句。"""
        key = str(bucket or "click").strip().lower()
        pool: list[Path] = []
        primary = [key, "click", "greet"]
        for name in primary:
            for wav in self.lines.get(name, []):
                if wav not in pool:
                    pool.append(wav)
        if not pool:
            for name in ("dizzy", "bye"):
                for wav in self.lines.get(name, []):
                    if wav not in pool:
                        pool.append(wav)
        if not pool and self.voice_dir.is_dir():
            for wav in sorted(self.voice_dir.glob("chat_*.wav")):
                if wav.is_file() and wav not in pool:
                    pool.append(wav)
        if not pool and self.chat_wav is not None and self.chat_wav.is_file():
            pool.append(self.chat_wav)
        return pool

    def play_pet_click(self, bucket: str = "click") -> dict[str, Any]:
        """0ms 播放一声真小狗短句 wav（点小狗 / 右键「叫一声」/ 空格与 V 快捷键共用）。"""
        if self.muted:
            return {"ok": True, "played": False, "muted": True, "file": ""}
        if not self.lines and not self.texts:
            self.reload()
        pool = self._click_pool(bucket)
        if not pool:
            return {"ok": False, "played": False, "muted": False, "file": "", "reason": "no_voice_files"}
        pick = pool[self._click_idx % len(pool)]
        if len(pool) > 1 and pick.name == self._last_played:
            self._click_idx += 1
            pick = pool[self._click_idx % len(pool)]
        self._click_idx += 1
        played = self._play_wav_async(pick)
        return {
            "ok": played,
            "played": played,
            "muted": False,
            "file": pick.name if played else "",
            "bucket": str(bucket or "click"),
        }

    def metrics(self) -> dict[str, Any]:
        """返回非敏感语音性能与命中率指标（不含原文与绝对路径）。"""
        with self._lock:
            m = dict(self._metrics)
        total_lookups = int(m["bank_hits"]) + int(m["lru_hits"]) + int(m["misses"])
        hit_rate = round((m["bank_hits"] + m["lru_hits"]) / total_lookups, 4) if total_lookups > 0 else 0.0
        m["total_lookups"] = total_lookups
        m["cache_hit_rate"] = hit_rate
        m["phrase_count"] = len(self.texts)
        lru_files = list(self.lru_dir.glob("lru_*.wav")) if self.lru_dir.is_dir() else []
        m["lru_entries"] = len(lru_files)
        m["lru_bytes"] = sum(p.stat().st_size for p in lru_files if p.is_file())
        m["lru_max_bytes"] = int(self.lru_max_bytes)
        m["muted"] = self.muted
        m["nfe_step"] = int(self.nfe_step)
        m["speed"] = float(self.speed)
        return m

    def info(self) -> dict[str, Any]:
        return {
            "available": bool(self.texts or self.lines or self.chat_wav),
            "phrase_count": len(self.texts),
            "click_count": len(self._click_pool("click")),
            "voice_dir": str(self.voice_dir),
            "muted": self.muted,
            "nfe_step": int(self.nfe_step),
            "allowed_nfe_steps": list(ALLOWED_NFE_STEPS),
            "speed": float(self.speed),
            "f5_url_configured": bool(self._f5_url()),
            "cloud": self.cloud.status(),
            "metrics": self.metrics(),
        }
