"""可选云端备用克隆音色通道（按量计费，默认关闭）。

硬约束：
- 默认 ``enabled = False``：未手动开启前绝不发起任何云端 TTS 请求；
- 凭据只读环境变量（``SILICONFLOW_API_KEY`` / ``FISH_AUDIO_API_KEY``）或外置配置，
  绝不写入日志、源码、错误信息或接口响应；
- 仅支持 HTTPS（回环地址可用于本地联调），防止凭据被明文发往不可信端点；
- 本模块 import 与构造均零网络请求，只有显式调用 ``synthesize`` 才会联网。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

_LOG = logging.getLogger("ppn.cloud_tts")

SILICONFLOW_DEFAULT_URL = "https://api.siliconflow.cn/v1/audio/speech"
FISH_AUDIO_DEFAULT_URL = "https://api.fish.audio/v1/tts"
SILICONFLOW_DEFAULT_MODEL = "FunAudioLLM/CosyVoice2-0.5B"
FISH_AUDIO_DEFAULT_MODEL = "speech-1.6"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_TEXT_CHARS = 300
SUPPORTED_PROVIDERS = ("siliconflow", "fish_audio")


def _env_str(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _env_flag(name: str) -> bool | None:
    raw = _env_str(name).lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def _looks_like_wav(data: bytes) -> bool:
    return len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


@dataclass(frozen=True)
class CloudTTSConfig:
    enabled: bool = False
    provider: str = "siliconflow"
    voice: str = ""
    reference_id: str = ""
    model: str = ""
    api_key: str = ""
    endpoint: str = ""

    @property
    def configured(self) -> bool:
        if not self.api_key:
            return False
        if self.provider == "fish_audio":
            return bool(self.reference_id)
        return bool(self.voice)

    @property
    def credential_source(self) -> str:
        if not self.api_key:
            return "missing"
        return "env" if (os.environ.get("SILICONFLOW_API_KEY") or os.environ.get("FISH_AUDIO_API_KEY")) else "config"


def _settings_value(settings: Mapping[str, Any], key: str, default: str = "") -> str:
    """兼容嵌套 voice.cloud_tts / cloud_tts 与扁平 cloud_tts_* 两种外置配置写法。"""
    candidates = []
    for section in ("cloud_tts", "cloud"):
        sub = settings.get(section)
        if isinstance(sub, Mapping):
            candidates.append(sub)
    candidates.append(settings)
    for node in candidates:
        if key in node and node[key] is not None:
            return str(node[key]).strip()
    # 旧版 v2_config.json 的扁平键；密钥绝不从扁平配置读取，只认环境变量。
    if key != "api_key":
        flat = f"cloud_tts_{key}"
        if flat in settings and settings[flat] is not None:
            return str(settings[flat]).strip()
    return default


def load_cloud_config(settings: Mapping[str, Any] | None = None) -> CloudTTSConfig:
    """从外置配置 + 环境变量解析云端通道；默认关闭。"""
    settings = settings or {}
    provider = (
        _env_str("PUPPY_CLOUD_TTS_PROVIDER")
        or _settings_value(settings, "provider", "siliconflow")
        or "siliconflow"
    ).lower()
    if provider not in SUPPORTED_PROVIDERS:
        provider = "siliconflow"

    enabled = bool(_settings_value(settings, "enabled", "") in ("1", "true", "True", "yes", "on"))
    env_enabled = _env_flag("PUPPY_CLOUD_TTS_ENABLED")
    if env_enabled is not None:
        enabled = env_enabled

    voice = _env_str("PUPPY_CLOUD_TTS_VOICE") or _settings_value(settings, "voice", "")
    reference_id = _env_str("PUPPY_CLOUD_TTS_REFERENCE_ID") or _settings_value(
        settings, "reference_id", ""
    )
    model = _env_str("PUPPY_CLOUD_TTS_MODEL") or _settings_value(settings, "model", "")
    if provider == "fish_audio":
        model = model or FISH_AUDIO_DEFAULT_MODEL
    else:
        model = model or SILICONFLOW_DEFAULT_MODEL

    key = _env_str("PUPPY_CLOUD_TTS_KEY")
    if not key:
        key = _env_str("FISH_AUDIO_API_KEY") if provider == "fish_audio" else _env_str("SILICONFLOW_API_KEY")
    if not key:
        key = _settings_value(settings, "api_key", "")

    endpoint = _env_str("PUPPY_CLOUD_TTS_URL") or _settings_value(settings, "endpoint", "")
    if not endpoint:
        endpoint = FISH_AUDIO_DEFAULT_URL if provider == "fish_audio" else SILICONFLOW_DEFAULT_URL
    return CloudTTSConfig(
        enabled=bool(enabled),
        provider=provider,
        voice=voice[:512],
        reference_id=reference_id[:512],
        model=model[:160],
        api_key=key,
        endpoint=endpoint,
    )


def _endpoint_allowed(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() == "https":
        return bool(parts.hostname)
    if parts.scheme.lower() == "http":
        return (parts.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    return False


class CloudCloneTTS:
    """云端备用 TTS 客户端；未显式开启时 ``enabled`` 恒为 False。"""

    def __init__(
        self,
        *,
        settings_provider: Callable[[], Mapping[str, Any]] | None = None,
        cache_dir: Path | str | None = None,
        timeout_s: float = 25.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self._settings_provider = settings_provider or (lambda: {})
        self.cache_dir = Path(cache_dir).expanduser().resolve() if cache_dir else None
        self.timeout_s = max(5.0, float(timeout_s))
        self._logger = logger or _LOG
        self._lock = threading.Lock()

    def config(self) -> CloudTTSConfig:
        try:
            settings = self._settings_provider() or {}
        except Exception:  # noqa: BLE001 - 配置读取失败时保持关闭
            settings = {}
        return load_cloud_config(settings if isinstance(settings, Mapping) else {})

    @property
    def enabled(self) -> bool:
        return bool(self.config().enabled)

    @property
    def configured(self) -> bool:
        return bool(self.config().configured)

    def status(self) -> dict[str, Any]:
        cfg = self.config()
        return {
            "enabled": bool(cfg.enabled),
            "provider": cfg.provider,
            "configured": bool(cfg.configured),
            "credential_source": cfg.credential_source,
            "voice_set": bool(cfg.voice),
            "reference_set": bool(cfg.reference_id),
            "voice": cfg.voice,
            "reference_id": cfg.reference_id,
            "model": cfg.model,
            "billing": "按量计费",
            "default_off": True,
        }

    def _cache_path(self, text: str, cfg: CloudTTSConfig) -> Path | None:
        if self.cache_dir is None:
            return None
        key = hashlib.sha1(
            f"{cfg.provider}|{cfg.voice}|{cfg.reference_id}|{cfg.model}|{text}".encode("utf-8")
        ).hexdigest()[:20]
        return self.cache_dir / f"cloud_{key}.wav"

    def synthesize_cached(self, text: str) -> Path | None:
        """返回可播放的 wav 路径；未开启 / 未配置 / 请求失败均返回 None。"""
        clean = str(text or "").strip()
        cfg = self.config()
        if not cfg.enabled or not cfg.configured or not clean:
            return None
        cached = self._cache_path(clean, cfg)
        if cached is not None and cached.is_file():
            try:
                os.utime(cached, None)
            except OSError:
                pass
            return cached

        raw = self.synthesize(clean, cfg=cfg)
        if not raw:
            return None
        if cached is None:
            return None
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(cached)
        except OSError:
            return None
        return cached

    def synthesize(self, text: str, *, cfg: CloudTTSConfig | None = None) -> bytes | None:
        """显式联网合成；默认关闭时直接返回 None（零请求）。"""
        clean = str(text or "").strip()[:MAX_TEXT_CHARS]
        cfg = cfg or self.config()
        if not cfg.enabled or not cfg.configured or not clean:
            return None
        if not _endpoint_allowed(cfg.endpoint):
            self._logger.warning("[cloud-tts] endpoint_blocked provider=%s", cfg.provider)
            return None

        if cfg.provider == "fish_audio":
            payload = {
                "text": clean,
                "reference_id": cfg.reference_id,
                "format": "wav",
                "model": cfg.model,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cfg.api_key}",
                "model": cfg.model,
            }
        else:
            payload = {
                "model": cfg.model,
                "voice": cfg.voice,
                "input": clean,
                "response_format": "wav",
                "sample_rate": 24000,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cfg.api_key}",
            }

        req = urllib.request.Request(
            cfg.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            self._logger.warning(
                "[cloud-tts] request_failed provider=%s chars=%d err=%s",
                cfg.provider,
                len(clean),
                type(exc).__name__,
            )
            return None
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if len(raw) > MAX_RESPONSE_BYTES or not _looks_like_wav(raw):
            self._logger.warning(
                "[cloud-tts] invalid_wav provider=%s chars=%d bytes=%d elapsed_ms=%.1f",
                cfg.provider,
                len(clean),
                len(raw),
                elapsed_ms,
            )
            return None
        self._logger.info(
            "[cloud-tts] synth_ok provider=%s chars=%d bytes=%d elapsed_ms=%.1f",
            cfg.provider,
            len(clean),
            len(raw),
            elapsed_ms,
        )
        return raw

    def speak_async(self, text: str, on_wav: Callable[[Path], None]) -> bool:
        """后台合成并回调 wav 路径；返回是否已接受（未开启时 False，零请求）。"""
        cfg = self.config()
        if not cfg.enabled or not cfg.configured:
            return False
        clean = str(text or "").strip()
        if not clean:
            return False

        def _worker() -> None:
            path = self.synthesize_cached(clean)
            if path is None:
                return
            try:
                on_wav(path)
            except Exception:  # noqa: BLE001 - 播放失败不影响主流程
                self._logger.debug("[cloud-tts] play_callback_failed", exc_info=True)

        threading.Thread(target=_worker, name="ppn-cloud-tts", daemon=True).start()
        return True
