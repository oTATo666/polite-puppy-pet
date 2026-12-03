"""18 条 0 延迟短句语音播放器（纯标准库 winsound，零重依赖）。

语音包位于外置 user_data/voices/小狗/（绝不进 repo/ 与发布包）。
聊天回复命中 manifest.json -> texts 时异步秒播，支持静音开关。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_STRIP_CHARS = " \t\r\n。！？!?,，~～…·"


class VoicePlayer:
    """读取外置语音包 manifest.json，命中短句时通过 winsound 异步播放。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        profile_name: str = "小狗",
        muted: bool = False,
    ) -> None:
        self.voice_dir = Path(data_dir) / "voices" / profile_name
        self.muted = bool(muted)
        self.texts: dict[str, Path] = {}
        self.reload()

    def reload(self) -> None:
        self.texts.clear()
        manifest = self.voice_dir / "manifest.json"
        if not manifest.is_file():
            return
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        raw_texts = data.get("texts") if isinstance(data, dict) else None
        if not isinstance(raw_texts, dict):
            return
        for phrase, filename in raw_texts.items():
            if not isinstance(phrase, str) or not isinstance(filename, str):
                continue
            wav = self.voice_dir / filename
            if wav.is_file():
                self.texts[phrase.strip(_STRIP_CHARS)] = wav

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

    def play_for_reply(self, bubbles: list[str] | str) -> str | None:
        """若未静音且命中短句，异步播放对应 wav；返回播放的文件名或 None。"""
        if self.muted:
            return None
        wav = self.match(bubbles)
        if wav is None:
            return None
        if sys.platform == "win32":
            try:
                import winsound

                winsound.PlaySound(str(wav), winsound.SND_FILENAME | winsound.SND_ASYNC)
            except Exception:  # noqa: BLE001 - 音频设备异常绝不中断聊天
                return None
        return wav.name

    def info(self) -> dict[str, Any]:
        return {
            "available": bool(self.texts),
            "phrase_count": len(self.texts),
            "muted": self.muted,
        }
