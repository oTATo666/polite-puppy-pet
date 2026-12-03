# -*- coding: utf-8 -*-
"""批次 R · R2.2 本地离线识别与内存环形音频缓冲（RT3/RT5/RT6 硬规则）。

硬规则：
  - RT3：麦克风 PCM16 只进内存环形缓冲（<= 30 秒），会话结束立即清零，绝不写盘、绝不上传、日志不记正文。
  - RT5：sherpa-onnx / sounddevice 均为懒加载可选依赖，缺失或模型缺失时清晰报错供上层回退 legacy。
  - RT6：绝不自动联网下载模型；只校验 models/asr/manifest.json 记录的 SHA-256。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("puppy.asr_local")

SAMPLE_RATE = 16000
BYTES_PER_SEC = SAMPLE_RATE * 2  # 16-bit mono PCM
MAX_RING_SECONDS = 30


class RingAudioBuffer:
    """纯内存环形音频缓冲（<=30 秒），clear() 立即清零，零磁盘 I/O。"""

    def __init__(self, max_seconds: int = MAX_RING_SECONDS, sample_rate: int = SAMPLE_RATE):
        self.max_seconds = min(MAX_RING_SECONDS, max(1, int(max_seconds)))
        self.sample_rate = int(sample_rate)
        self.max_bytes = self.max_seconds * self.sample_rate * 2
        self._buf = bytearray()

    def append(self, pcm16: bytes) -> None:
        if not pcm16:
            return
        self._buf.extend(pcm16)
        if len(self._buf) > self.max_bytes:
            excess = len(self._buf) - self.max_bytes
            del self._buf[:excess]

    def snapshot(self) -> bytes:
        return bytes(self._buf)

    def clear(self) -> None:
        for i in range(len(self._buf)):
            self._buf[i] = 0
        self._buf.clear()

    def __len__(self) -> int:
        return len(self._buf)


def verify_model_manifest(model_dir: Path | str) -> dict[str, Any]:
    """校验 models/asr/manifest.json 里的每个模型文件是否存在且 SHA-256 匹配（绝不联网下载）。"""
    d = Path(model_dir)
    mf = d / "manifest.json"
    if not mf.is_file():
        raise RuntimeError(f"未找到本地识别模型清单：{mf}（请手动放置模型文件，程序绝不自动下载）")
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"模型清单无法解析：{exc}") from exc

    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or not files:
        raise RuntimeError("模型清单缺少 files 列表")

    for item in files:
        if not isinstance(item, dict) or not item.get("name") or not item.get("sha256"):
            raise RuntimeError("模型清单条目格式无效")
        fp = d / str(item["name"])
        if not fp.is_file():
            raise RuntimeError(f"缺少离线识别模型文件：{fp.name}")
        want = str(item["sha256"]).strip().lower()
        actual = hashlib.sha256(fp.read_bytes()).hexdigest().lower()
        if actual != want:
            raise RuntimeError(f"模型文件哈希校验失败：{fp.name}（拒绝加载）")
    return data


class LocalASR:
    """本地离线语音识别器（支持注入后端引擎供单测；缺依赖/缺模型走 RT5 降级）。"""

    def __init__(
        self,
        engine: str = "zipformer",
        model_dir: Path | str = "models/asr",
        backend: Any = None,
        finalize_timeout_s: float = 5.0,
    ):
        self.engine = str(engine or "zipformer")
        self.model_dir = Path(model_dir)
        self.finalize_timeout_s = float(finalize_timeout_s)
        self.ring = RingAudioBuffer(MAX_RING_SECONDS)
        self._backend = backend
        self._last_partial = ""
        self._last_rtf = 0.0

        if self._backend is None:
            verify_model_manifest(self.model_dir)
            try:
                import sherpa_onnx  # type: ignore  # noqa: F401
            except ImportError as exc:
                raise RuntimeError("未安装可选依赖 sherpa-onnx，已回退备用识别（legacy）") from exc
            self._backend = self._init_sherpa_backend()

    def _init_sherpa_backend(self) -> Any:
        raise RuntimeError("请在 Windows 本机按 R0 选型结果配置 sherpa-onnx 模型路径")

    def reset(self) -> None:
        self.ring.clear()
        self._last_partial = ""
        if hasattr(self._backend, "reset"):
            self._backend.reset()

    def feed(self, pcm16: bytes) -> None:
        if not pcm16:
            return
        self.ring.append(pcm16)
        if hasattr(self._backend, "feed"):
            self._backend.feed(pcm16)

    def partial(self) -> str:
        if hasattr(self._backend, "partial"):
            self._last_partial = str(self._backend.partial() or "")
        return self._last_partial

    def partial_chars(self) -> int:
        """只返回字数供前端 puppy:rt-partial 使用，不外泄转写正文。"""
        return len(self.partial().strip())

    def finalize(self) -> tuple[str, bool]:
        """结束当前回合转写并立即清零内存缓冲；日志只记字数与耗时（RT3）。"""
        audio_s = max(len(self.ring) / float(BYTES_PER_SEC), 0.001)
        t0 = time.perf_counter()
        try:
            if hasattr(self._backend, "finalize"):
                res = self._backend.finalize()
                if isinstance(res, tuple):
                    text, ok = str(res[0] or "").strip(), bool(res[1])
                else:
                    text, ok = str(res or "").strip(), bool(res)
            else:
                text, ok = "", False
            dt = time.perf_counter() - t0
            if dt > self.finalize_timeout_s:
                log.warning("ASR finalize 超时：%.0f ms", dt * 1000.0)
                return "", False
            self._last_rtf = round(dt / audio_s, 3)
            # RT3：日志严格只记字数与耗时，绝不打印转写正文
            log.info("ASR finalize 完成：chars=%d ms=%.1f rtf=%.3f", len(text), dt * 1000.0, self._last_rtf)
            return text, (ok and len(text) > 0)
        except TimeoutError:
            log.warning("ASR finalize 超时")
            return "", False
        finally:
            self.ring.clear()
            self._last_partial = ""

    @property
    def last_rtf(self) -> float:
        return self._last_rtf
