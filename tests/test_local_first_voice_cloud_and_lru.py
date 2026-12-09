"""本地优先语音链、云端备用默认关闭、200 MB LRU 与分句流水线专项测试。"""
from __future__ import annotations

import io
import sys
import wave
from pathlib import Path

from app.core.cloud_clone_tts import CloudCloneTTS
from app.core.contract import CONTRACT_C_LRU_MAX_BYTES
from app.pet_shell import legacy_host
from app.pet_shell.voice_player import VoicePlayer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _wav_bytes(frames: int = 800, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, limit: int | None = None) -> bytes:
        return self._payload[:limit] if limit else self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


def test_cloud_tts_default_off_makes_zero_network_requests(monkeypatch):
    for name in (
        "PUPPY_CLOUD_TTS_ENABLED",
        "PUPPY_CLOUD_TTS_KEY",
        "SILICONFLOW_API_KEY",
        "FISH_AUDIO_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    called: list[str] = []
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **k: called.append("called"),
    )
    cloud = CloudCloneTTS(
        settings_provider=lambda: {
            "cloud_tts": {
                "enabled": False,
                "provider": "siliconflow",
                "voice": "voice:test",
                "api_key": "sk-should-not-be-used",
            }
        }
    )
    assert cloud.enabled is False
    assert cloud.synthesize("你好") is None
    assert called == []
    status = cloud.status()
    assert status["enabled"] is False
    assert "api_key" not in status


def test_cloud_tts_enabled_uses_https_and_redacts_key(monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sk-test-secret")
    monkeypatch.delenv("PUPPY_CLOUD_TTS_ENABLED", raising=False)
    captured: dict = {}

    def _fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["body"] = req.data
        return _FakeResponse(_wav_bytes(1200))

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    cloud = CloudCloneTTS(
        settings_provider=lambda: {
            "cloud_tts": {
                "enabled": True,
                "provider": "siliconflow",
                "voice": "voice:puppy",
            }
        }
    )
    status = cloud.status()
    assert status["enabled"] is True and status["configured"] is True
    assert "api_key" not in status and "sk-test-secret" not in str(status)
    raw = cloud.synthesize("今晚十点零五分")
    assert raw is not None and raw[:4] == b"RIFF"
    assert captured["url"].startswith("https://")
    assert captured["auth"] == "Bearer sk-test-secret"
    assert b"voice:puppy" in captured["body"]


def test_cloud_tts_rejects_non_https_endpoint(monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sk-test-secret")
    called: list[str] = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: called.append("called"))
    cloud = CloudCloneTTS(
        settings_provider=lambda: {
            "cloud_tts": {
                "enabled": True,
                "provider": "siliconflow",
                "voice": "voice:puppy",
                "endpoint": "http://evil.example.com/v1/audio/speech",
            }
        }
    )
    assert cloud.synthesize("你好") is None
    assert called == []


def test_cloud_tts_reads_flat_legacy_v2_config(monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sk-test-secret")
    monkeypatch.delenv("PUPPY_CLOUD_TTS_ENABLED", raising=False)
    cloud = CloudCloneTTS(
        settings_provider=lambda: {
            "cloud_tts_enabled": True,
            "cloud_tts_provider": "siliconflow",
            "cloud_tts_voice": "voice:legacy-puppy",
        }
    )
    assert cloud.enabled is True
    assert cloud.configured is True
    assert "sk-test-secret" not in str(cloud.status())


def test_voice_player_lru_enforces_200mb_default_and_byte_cap(tmp_path):
    vp = VoicePlayer(tmp_path, lru_max_bytes=1024 * 1024)
    assert vp.lru_max_bytes == 1024 * 1024
    big = _wav_bytes(300000)  # ~600 KB
    for idx in range(3):
        assert vp.store_cached_wav(f"200MB上限测试句子{idx}", big) is not None
        total = sum(p.stat().st_size for p in vp.lru_dir.glob("lru_*.wav"))
        assert total <= 1024 * 1024
    assert len(list(vp.lru_dir.glob("lru_*.wav"))) <= 1
    assert VoicePlayer(tmp_path).lru_max_bytes == CONTRACT_C_LRU_MAX_BYTES == 200 * 1024 * 1024


def test_voice_chunk_pipeline_splits_chinese_punctuation():
    sys.path.insert(0, str(REPO_ROOT / "legacy_v29"))
    from voice_chunk import chunk_text

    text = "第一句比较长一些内容。第二句也比较长一些内容！第三句同样比较长一些内容。第四句最后比较长一些内容"
    chunks = chunk_text(text)
    assert len(chunks) >= 3
    assert "".join(chunks) == text
    assert chunks[0] and len(chunks[0]) <= 24


def test_voice_chain_source_has_no_windows_tts_fallback():
    vp_src = (REPO_ROOT / "app" / "pet_shell" / "voice_player.py").read_text(encoding="utf-8")
    main_src = (REPO_ROOT / "legacy_v29" / "main.py").read_text(encoding="utf-8")
    for token in ("System.Speech", "SpeechSynthesizer", "speak_system_exact", "sapi"):
        assert token not in vp_src, f"voice_player.py 仍含系统语音符号：{token}"
    for token in (
        "sapi-fallback",
        "_sapi_speak",
        "SpeechSsmlAsync",
        "POLITE_PUPPY_SPEAK_TEXT",
        "Microsoft Huihui",
        "System.Speech.Synthesis",
    ):
        assert token not in main_src, f"legacy_v29/main.py 仍含系统 TTS 降级符号：{token}"


def test_f5_warmup_preloads_model_and_ref_without_full_synthesis():
    src = (REPO_ROOT / "legacy_v29" / "tools" / "f5_server.py").read_text(encoding="utf-8")
    start = src.index("def _warmup()")
    end = src.index("def do_synth", start)
    body = src[start:end]
    assert "_load_engine()" in body
    assert "_prep_ref(" in body
    assert 'synth("嗯"' not in body


def test_legacy_clone_status_off_without_service(monkeypatch, tmp_path):
    monkeypatch.delenv("VOICE_TTS_URL", raising=False)
    monkeypatch.setenv("VOICE_TTS_URL", "http://127.0.0.1:65534/v1/audio/speech")
    mod = legacy_host.load_legacy_module(tmp_path, force_reload=True)
    try:
        monkeypatch.setattr(mod, "_port_listening", lambda host, port: False)
        status = mod.clone_service_status()
        assert status["state"] == "off"
        assert status["ready"] is False
        assert status["label"]
        assert mod._cloud_tts_status()["enabled"] is False
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)
