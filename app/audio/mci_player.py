"""M6 外置曲库播放器：纯 ctypes 调用 Windows winmm.dll MCI，零第三方重依赖。

设计约束：
- 只扫描外置 `user_data/songs/`（.mp3 / .wav），绝不把任何音频打进 repo/ 或发布包；
- 支持后台异步播放、随时暂停 / 恢复 / 立即停止打断（不阻塞 UI）；
- 内部驱动 `app.audio.controller.PlaybackController` 状态机；
- 支持注入 `mci_fn` 实现 100% 无头单元测试；无歌曲时返回优雅空态提示，绝不报错。
"""
from __future__ import annotations

import ctypes
import json
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from app.audio.controller import PlaybackController, Track

AUDIO_SUFFIXES = {".mp3", ".wav"}
MCI_ALIAS = "ppn_bgm"
EMPTY_HINT = "将翻唱音频放入 user_data/songs/ 即可播放"


def _default_mci_send(command: str) -> tuple[int, str]:
    """调用 Windows winmm.dll mciSendStringW；非 Windows 环境返回 (0, '')。"""
    if sys.platform != "win32":
        return 0, ""
    buf = ctypes.create_unicode_buffer(256)
    err = int(ctypes.windll.winmm.mciSendStringW(command, buf, len(buf), None))
    return err, buf.value


class MciSongPlayer:
    """外置曲库扫描 + Win32 MCI 异步播放控制器。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        mci_fn: Callable[[str], tuple[int, str]] | None = None,
    ) -> None:
        self.songs_dir = Path(data_dir) / "songs"
        self.songs_dir.mkdir(parents=True, exist_ok=True)
        self._mci = mci_fn or _default_mci_send
        self.controller = PlaybackController()
        self._lock = threading.Lock()
        self._alias_open = False

    def _load_manifest_titles(self) -> dict[str, str]:
        mf = self.songs_dir / "manifest.json"
        if not mf.is_file():
            return {}
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        titles: dict[str, str] = {}
        items = data.get("songs") if isinstance(data, dict) else None
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and it.get("file"):
                    titles[str(it["file"])] = str(it.get("title") or it.get("name") or it["file"])
        return titles

    def list_songs(self) -> list[dict[str, Any]]:
        if not self.songs_dir.is_dir():
            return []
        titles = self._load_manifest_titles()
        out: list[dict[str, Any]] = []
        for p in sorted(self.songs_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES:
                out.append({
                    "track_id": p.name,
                    "title": titles.get(p.name, p.stem),
                    "file": p.name,
                    "size_kb": round(p.stat().st_size / 1024, 1),
                })
        return out

    def _find_song(self, track_id: str) -> Path | None:
        name = Path(str(track_id or "")).name
        if not name:
            return None
        candidate = self.songs_dir / name
        if candidate.is_file() and candidate.suffix.lower() in AUDIO_SUFFIXES:
            return candidate
        return None

    def _close_mci(self) -> None:
        if self._alias_open:
            try:
                self._mci(f"stop {MCI_ALIAS}")
                self._mci(f"close {MCI_ALIAS}")
            except Exception:  # noqa: BLE001
                pass
            self._alias_open = False

    def play(self, track_id: str) -> dict[str, Any]:
        song_path = self._find_song(track_id)
        if song_path is None:
            return {"ok": False, "error": f"未找到音频文件：{track_id}", "status": self.status()}

        with self._lock:
            self._close_mci()
            self.controller.interrupt()
            safe_path = str(song_path.resolve()).replace('"', "")
            err_open, _ = self._mci(f'open "{safe_path}" type mpegvideo alias {MCI_ALIAS}')
            if err_open != 0:
                return {"ok": False, "error": f"打开音频失败（MCI={err_open}）", "status": self.status()}
            self._alias_open = True
            err_play, _ = self._mci(f"play {MCI_ALIAS}")
            if err_play != 0:
                self._close_mci()
                return {"ok": False, "error": f"播放音频失败（MCI={err_play}）", "status": self.status()}
            track = Track(track_id=song_path.name, path=str(song_path), priority=1)
            self.controller.submit(track)
        return {"ok": True, "track_id": song_path.name, "title": song_path.stem, "status": self.status()}

    def pause(self) -> dict[str, Any]:
        with self._lock:
            ev = self.controller.pause()
            if ev is None:
                return {"ok": False, "error": "当前未在播放", "status": self.status()}
            if self._alias_open:
                self._mci(f"pause {MCI_ALIAS}")
        return {"ok": True, "status": self.status()}

    def resume(self) -> dict[str, Any]:
        with self._lock:
            ev = self.controller.resume()
            if ev is None:
                return {"ok": False, "error": "当前未处于暂停状态", "status": self.status()}
            if self._alias_open:
                self._mci(f"resume {MCI_ALIAS}")
        return {"ok": True, "status": self.status()}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._close_mci()
            self.controller.interrupt()
        return {"ok": True, "status": self.status()}

    def status(self) -> dict[str, Any]:
        songs = self.list_songs()
        snap = self.controller.snapshot()
        return {
            "state": snap["state"],
            "current": snap["current"],
            "songs": songs,
            "hint": "" if songs else EMPTY_HINT,
        }
