"""真小狗 0ms 快取 + F5-TTS 自由文本 + Windows 原生语音保底播放器。

硬安全与隔离约束：
- 语音包位于外置 user_data/voices/profiles/小狗/（兼容旧 user_data/voices/小狗/），绝不进 repo/ 与发布包；
- 动态合成缓存严格写入外置 user_data/.voice_cache/phrase_lru/（LRU 淘汰），绝不写入打包临时目录或源码目录；
- 命中短句台词库或本地 LRU 缓存时走 0ms 直出 winsound 异步通道；
- 未命中时异步调用本机 F5-TTS，并把新句回填外置 LRU；
- F5 未配置、繁忙、超时或失败时，必须用 Windows System.Speech 精确朗读原句；
- 冷启动异步预热在后台守护线程执行，绝不阻塞主窗口与托盘渲染；仅记录非敏感耗时与命中率指标；
- 严格遵循静音开关；只有快取、F5 与原生语音都不可用时才降级为小狗音效。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from app.core.contract import (
    CONTRACT_C_ACTIVE_FILENAME,
    CONTRACT_C_DEFAULT_PROFILE,
    CONTRACT_C_F5_DEGRADE_ORDER,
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
HIGH_FREQ_PHRASE_ALIASES: Mapping[str, tuple[str, ...]] = CONTRACT_C_PHRASE_ALIASES
F5_DEGRADE_ORDER: tuple[str, ...] = CONTRACT_C_F5_DEGRADE_ORDER
_SYSTEM_SPEECH_TIMEOUT_S = 22.0
_F5_SYNTH_TIMEOUT_S = 12.0


def normalize_phrase(text: Any) -> str:
    """标准化短句归一化键（委托契约 C 单源实现）。"""
    return contract_normalize_phrase(text)


def _phrase_cache_filename(norm_key: str) -> str:
    return contract_phrase_cache_filename(norm_key)


class VoicePlayer:
    """读取外置语音包 manifest.json + 外置 LRU 缓存，支持 0ms 直出与异步预热。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        profile_name: str = CONTRACT_C_DEFAULT_PROFILE,
        muted: bool = False,
        lru_max_entries: int = DEFAULT_LRU_MAX_ENTRIES,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.profile_name = str(profile_name or CONTRACT_C_DEFAULT_PROFILE)
        self.voice_dir = self._resolve_voice_dir()
        self.lru_dir = self.data_dir / CONTRACT_C_LRU_SUBDIR
        self.lru_max_entries = max(CONTRACT_C_LRU_MIN_ENTRIES, int(lru_max_entries))
        self.muted = bool(muted)
        self.texts: dict[str, Path] = {}
        self.lines: dict[str, list[Path]] = {}
        self.chat_wav: Path | None = None
        self._click_idx: int = 0
        self._last_played: str = ""
        self._lock = threading.RLock()

        # 非敏感性能与命中率指标（绝不记录任何原文文本或绝对路径）
        self._metrics: dict[str, Any] = {
            "bank_hits": 0,
            "lru_hits": 0,
            "misses": 0,
            "system_speech_hits": 0,
            "degraded_hits": 0,
            "last_hit_kind": "none",
            "warmup_state": "idle",
            "warmup_ms": None,
            "warmup_fallback": False,
        }
        self._warmup_thread: threading.Thread | None = None
        self.reload()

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

    def _match_phrase_bank(self, text: str) -> Path | None:
        """按归一化键 + 高频交互别名映射匹配外置语音包短句。"""
        norm = normalize_phrase(text)
        if not norm or not self.texts:
            return None
        direct = self.texts.get(norm)
        if direct is not None and direct.is_file():
            return direct
        # 高频交互别名表精准映射（如「好的！」->「好」，「已确认放行」->「好」）
        aliases = HIGH_FREQ_PHRASE_ALIASES.get(norm)
        if aliases:
            for cand in aliases:
                hit = self.texts.get(normalize_phrase(cand))
                if hit is not None and hit.is_file():
                    return hit
        # 温和前缀匹配（仅限短句且长度差 <= 2，避免把长回复错配为单字录音）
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
                os.utime(lru_file, None)  # LRU 命中刷新 mtime
            except OSError:
                pass
            return lru_file, "lru_cache"
        return None, "miss"

    def store_cached_wav(self, text: str, wav_bytes: bytes) -> Path | None:
        """将新合成的有效 RIFF/WAVE 音频写入外置 user_data/.voice_cache/phrase_lru/ 并执行 LRU 淘汰。"""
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
                # 按 mtime 淘汰超出上限的最旧条目
                files = sorted(self.lru_dir.glob("lru_*.wav"), key=lambda p: p.stat().st_mtime)
                if len(files) > self.lru_max_entries:
                    for stale in files[: len(files) - self.lru_max_entries]:
                        stale.unlink(missing_ok=True)
                return target
            except OSError:
                return None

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
    def _dynamic_f5_configured() -> bool:
        return bool((os.environ.get("VOICE_TTS_URL") or "").strip())

    def synthesize_local_f5(self, text: str) -> bytes | None:
        """调用配置的 OpenAI 兼容 F5-TTS 端点，返回真实 WAV bytes。"""
        url = (os.environ.get("VOICE_TTS_URL") or "").strip()
        clean = str(text or "").strip()
        if not url or not clean:
            return None
        payload = {
            "model": (os.environ.get("VOICE_TTS_MODEL") or "tts-1").strip(),
            "voice": (os.environ.get("VOICE_TTS_VOICE") or "小狗").strip(),
            "input": clean[:1000],
            "response_format": "wav",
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
            with urllib.request.urlopen(req, timeout=_F5_SYNTH_TIMEOUT_S) as resp:
                raw = resp.read()
            if len(raw) >= 44 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
                return raw
        except (OSError, ValueError, urllib.error.URLError):
            _LOG.info("[voice] f5_synth_unavailable")
        return None

    def speak_system_exact(self, text: str) -> bool:
        """用 Windows System.Speech 精确朗读自由文本；固定脚本、正文经环境变量传入。"""
        clean = str(text or "").replace("\x00", "").strip()
        if not clean or sys.platform != "win32":
            return False
        script = (
            "$ErrorActionPreference='Stop';"
            "Add-Type -AssemblyName System.Speech;"
            "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            "try{"
            "$v=$s.GetInstalledVoices()|Where-Object{"
            "$_.VoiceInfo.Culture.Name -like 'zh-*' -or "
            "$_.VoiceInfo.Name -match 'Chinese|Huihui|Yaoyao|Kangkang'"
            "}|Select-Object -First 1;"
            "if($v){$s.SelectVoice($v.VoiceInfo.Name)};"
            "$s.Rate=1;$s.Volume=85;$s.Speak($env:POLITE_PUPPY_SPEAK_TEXT)"
            "}finally{$s.Dispose()}"
        )
        env = os.environ.copy()
        env["POLITE_PUPPY_SPEAK_TEXT"] = clean[:1200]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    script,
                ],
                env=env,
                capture_output=True,
                timeout=_SYSTEM_SPEECH_TIMEOUT_S,
                creationflags=creationflags,
                check=False,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _record_system_speech(self) -> None:
        with self._lock:
            self._metrics["system_speech_hits"] += 1
            self._metrics["last_hit_kind"] = "system_speech"

    def _system_speech_result(self, text: str) -> dict[str, Any]:
        played = self.speak_system_exact(text)
        if played:
            self._record_system_speech()
        return {
            "ok": played,
            "played": played,
            "muted": False,
            "hit_kind": "system_speech" if played else "miss",
            "engine": "system_speech",
            "file": "",
        }

    def _degraded_result(self, *, fallback_text: str = "") -> dict[str, Any]:
        """原生语音也不可用时，才播小狗音效；再失败则明确返回不可播放。"""
        res = self.play_pet_click("click")
        with self._lock:
            self._metrics["degraded_hits"] += 1
            self._metrics["last_hit_kind"] = "degraded_click"
        res["hit_kind"] = "degraded_click"
        res["engine"] = "degraded_click"
        return res

    def play_for_reply(self, bubbles: list[str] | str) -> str | None:
        """当前回复先走 0ms 快取；未命中时启动自由文本动态合成/原生朗读。"""
        if self.muted:
            return None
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
        degrade_to_click: bool = True,
    ) -> dict[str, Any]:
        """统一发声入口：0ms 快取 -> F5 异步合成写 LRU -> Windows 原生精确朗读。"""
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
                "file": wav.name if played else "",
                "latency_ms": elapsed_ms,
            }

        with self._lock:
            self._metrics["misses"] += 1
            self._metrics["last_hit_kind"] = "miss"

        synth = synthesize_fn
        if synth is None and self._dynamic_f5_configured():
            synth = self.synthesize_local_f5

        if synth is not None:
            def _bg_synth() -> None:
                try:
                    raw = synth(text)
                    if raw:
                        saved = self.store_cached_wav(text, raw)
                        if saved is not None and not self.muted:
                            self._play_wav_async(saved)
                            _LOG.info("[voice] async_synth_cached file=%s", saved.name)
                            return
                except Exception as exc:  # noqa: BLE001
                    _LOG.warning("[voice] async_synth_failed err=%s", type(exc).__name__)
                if not self.muted and self.speak_system_exact(text):
                    self._record_system_speech()
                    return
                if degrade_to_click and not self.muted:
                    self._degraded_result(fallback_text=text)

            threading.Thread(target=_bg_synth, name="ppn-voice-synth", daemon=True).start()
            return {"ok": True, "played": False, "async": True, "muted": False, "hit_kind": "async_synth", "file": ""}

        native = self._system_speech_result(text)
        if native.get("played"):
            return native
        if degrade_to_click:
            return self._degraded_result(fallback_text=text)
        return {"ok": False, "played": False, "muted": False, "hit_kind": "miss", "file": ""}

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
        m["lru_entries"] = len(list(self.lru_dir.glob("lru_*.wav"))) if self.lru_dir.is_dir() else 0
        m["muted"] = self.muted
        return m

    def info(self) -> dict[str, Any]:
        return {
            "available": bool(self.texts or self.lines or self.chat_wav),
            "phrase_count": len(self.texts),
            "click_count": len(self._click_pool("click")),
            "voice_dir": str(self.voice_dir),
            "muted": self.muted,
            "metrics": self.metrics(),
        }
