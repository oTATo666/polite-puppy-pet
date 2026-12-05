"""真小狗 0 延迟短句/互动语音播放器（纯标准库 winsound，零重依赖）。

语音包位于外置 user_data/voices/profiles/小狗/（兼容旧 user_data/voices/小狗/，绝不进 repo/ 与发布包）。
- 聊天回复命中 manifest.json -> texts 时 0ms 异步秒播；
- 点击桌宠 / 右键「叫一声」/ 快捷键（空格 / V）时按 manifest.json -> lines.click / greet 轮播真小狗原声；
- 严格遵循静音开关，绝不调用 Windows SAPI 系统机械音。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_STRIP_CHARS = " \t\r\n。！？!?,，~～…·“”‘’\"'「」『』()（）"


class VoicePlayer:
    """读取外置语音包 manifest.json，命中短句或点击互动时通过 winsound 0ms 异步播放。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        profile_name: str = "小狗",
        muted: bool = False,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.profile_name = str(profile_name or "小狗")
        self.voice_dir = self._resolve_voice_dir()
        self.muted = bool(muted)
        self.texts: dict[str, Path] = {}
        self.lines: dict[str, list[Path]] = {}
        self.chat_wav: Path | None = None
        self._click_idx: int = 0
        self._last_played: str = ""
        self.reload()

    def _resolve_voice_dir(self) -> Path:
        """优先读取 voices/active.json -> profiles/<id>/，其次 profiles/<name>/，最后兼容 voices/<name>/。"""
        vroot = self.data_dir / "voices"
        active_id = self.profile_name
        active_file = vroot / "active.json"
        if active_file.is_file():
            try:
                data = json.loads(active_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and str(data.get("id") or "").strip():
                    active_id = str(data["id"]).strip()
            except (OSError, ValueError):
                pass
        for cand in (
            vroot / "profiles" / active_id,
            vroot / "profiles" / self.profile_name,
            vroot / active_id,
            vroot / self.profile_name,
        ):
            if (cand / "manifest.json").is_file() or cand.is_dir():
                return cand
        return vroot / "profiles" / self.profile_name

    def reload(self) -> None:
        self.voice_dir = self._resolve_voice_dir()
        self.texts.clear()
        self.lines.clear()
        self.chat_wav = None
        if not self.voice_dir.is_dir():
            return
        chat_cand = self.voice_dir / "chat.wav"
        if chat_cand.is_file():
            self.chat_wav = chat_cand
        manifest = self.voice_dir / "manifest.json"
        if not manifest.is_file():
            return
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        raw_texts = data.get("texts")
        if isinstance(raw_texts, dict):
            for phrase, filename in raw_texts.items():
                if not isinstance(phrase, str) or not isinstance(filename, str):
                    continue
                wav = self.voice_dir / filename
                if wav.is_file():
                    self.texts[phrase.strip(_STRIP_CHARS)] = wav
        raw_lines = data.get("lines")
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

    def match(self, bubbles: list[str] | str) -> Path | None:
        """按气泡优先顺序匹配 manifest.json -> texts，返回首个命中的 wav 路径。"""
        if not self.texts:
            return None
        candidates = [bubbles] if isinstance(bubbles, str) else list(bubbles)
        for seg in candidates:
            cleaned = str(seg or "").strip(_STRIP_CHARS)
            if not cleaned:
                continue
            if cleaned in self.texts:
                return self.texts[cleaned]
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

    def play_for_reply(self, bubbles: list[str] | str) -> str | None:
        """若未静音且命中短句，异步播放对应 wav；返回播放的文件名或 None。"""
        if self.muted:
            return None
        wav = self.match(bubbles)
        if wav is None:
            return None
        if not self._play_wav_async(wav):
            return None
        return wav.name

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

    def info(self) -> dict[str, Any]:
        return {
            "available": bool(self.texts or self.lines or self.chat_wav),
            "phrase_count": len(self.texts),
            "click_count": len(self._click_pool("click")),
            "voice_dir": str(self.voice_dir),
            "muted": self.muted,
        }
