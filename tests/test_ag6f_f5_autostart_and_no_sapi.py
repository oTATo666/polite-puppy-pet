"""AG-6f 专项测试：自动后台无感拉起隐藏 F5 服务 + 默认禁用 SAPI 机械音 + 标点归一与真小狗 wav 兜底。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import wave
from pathlib import Path

from app.pet_shell import legacy_host

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def _write_silence_wav(path: Path, frames: int = 800, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)
    return path


def _seed_puppy_voice_pack(data_dir: Path) -> Path:
    vroot = data_dir / "voices"
    pdir = vroot / "profiles" / "小狗"
    pdir.mkdir(parents=True, exist_ok=True)
    (vroot / "active.json").write_text(json.dumps({"id": "小狗"}, ensure_ascii=False), encoding="utf-8")
    (pdir / "profile.json").write_text(
        json.dumps(
            {
                "id": "小狗",
                "name": "小狗",
                "engine": "f5-tts",
                "ref": "ref.wav",
                "ref_text": "主要是实属大瓜,以后可以解释了。",
                "bank": 18,
                "source": {"seconds": 7.24},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "name": "小狗",
                "id": "小狗",
                "strict": False,
                "chat_text": "好呀，我在这儿呢，一起玩吧",
                "lines": {
                    "greet": ["chat_ok.wav", "chat_lailai.wav"],
                    "click": ["chat_wang.wav"],
                    "bye": ["chat_baibai.wav"],
                    "dizzy": ["chat_za.wav"],
                },
                "texts": {
                    "好": "chat_ok.wav",
                    "汪": "chat_wang.wav",
                    "拜拜": "chat_baibai.wav",
                    "来来": "chat_lailai.wav",
                    "咋了": "chat_za.wav",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for fn in ("chat.wav", "chat_ok.wav", "chat_wang.wav", "chat_baibai.wav", "chat_lailai.wav", "chat_za.wav", "ref.wav"):
        _write_silence_wav(pdir / fn)
    return vroot


def test_01_default_disables_sapi_and_falls_back_to_puppy_wav(monkeypatch, tmp_path):
    """默认 allow_sapi_fallback=False：F5 离线/超时绝不触发 SAPI 机械音，只走真小狗 wav 兜底。"""
    monkeypatch.delenv("VOICE_ALLOW_SYSTEM", raising=False)
    monkeypatch.delenv("VOICE_TTS_URL", raising=False)
    data_dir = tmp_path / "ud_no_sapi"
    _seed_puppy_voice_pack(data_dir)
    mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
    try:
        speech = mod.SpeechEngine()
        speech.pack.auto_pick("小狗")
        try:
            assert speech.allow_sapi_fallback is False
            assert speech.sapi_enabled is False

            sapi_called = []
            monkeypatch.setattr(speech, "_sapi_speak", lambda t: (sapi_called.append(t), True)[1])
            monkeypatch.setattr(speech.clone, "ready", lambda: True)
            monkeypatch.setattr(speech.clone, "speak", lambda t: {"ok": False, "message": "warming"})
            monkeypatch.setattr(speech.pack, "play_text", lambda p: (True, 0.42))
            monkeypatch.setattr(speech.pack, "play", lambda intent, text="": (True, 0.38))

            # 无标点命中、且 F5 正在预热 → 绝不调用 SAPI，走真小狗 pack-fallback
            r1 = speech.speak("今天天气真不错呀，我们去公园散步吧")
            assert r1["ok"] is True and r1["engine"] == "pack-fallback"
            assert sapi_called == [], f"默认模式绝不允许调用 SAPI 机械音，却被调用了：{sapi_called}"

            # 带情绪 intent 时同样走真小狗 pack-fallback 且不触碰 SAPI
            r2 = speech.speak("好开心能见到你呀，主人", intent="greet")
            assert r2["ok"] is True and r2["engine"] == "pack-fallback"
            assert sapi_called == []
        finally:
            speech.shutdown()
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)


def test_02_punctuation_normalization_hits_short_clips(tmp_path):
    """去标点/空白/引号归一化后，稳定命中 manifest.json -> texts 真小狗短句 wav。"""
    data_dir = tmp_path / "ud_norm"
    _seed_puppy_voice_pack(data_dir)
    mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
    try:
        pack = mod.VoicePack()
        assert pack.auto_pick("小狗") == "小狗"
        for raw, expected in (
            ("好！", "chat_ok.wav"),
            ("  「好」…… ", "chat_ok.wav"),
            ("汪~~！", "chat_wang.wav"),
            ("拜拜！", "chat_baibai.wav"),
            ("“来来”！", "chat_lailai.wav"),
            ("咋了？！", "chat_za.wav"),
        ):
            hit = pack.match_text(raw)
            assert hit is not None and hit.name == expected, f"文本 {raw!r} 期望命中 {expected}，实得 {hit}"
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)


def test_03_auto_launch_f5_uses_create_no_window_loopback_and_reaps_on_exit(monkeypatch, tmp_path):
    """自动后台拉起 F5 参数必含 CREATE_NO_WINDOW 与 127.0.0.1，且退出时彻底回收子进程。"""
    monkeypatch.delenv("VOICE_TTS_URL", raising=False)
    data_dir = tmp_path / "ud_f5_launch"
    vroot = _seed_puppy_voice_pack(data_dir)
    fake_py = tmp_path / "voice-clone-env" / "Scripts" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_bytes(b"MZ")

    mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
    try:
        monkeypatch.setattr(mod, "clone_python", lambda: fake_py)
        monkeypatch.setattr(mod, "_port_listening", lambda h, p: False)

        captured: dict = {}

        class _DummyProc:
            pid = 42424
            terminated = False
            killed = False
            _rc = None

            def poll(self):
                return self._rc

            def terminate(self):
                self.terminated = True
                self._rc = 0

            def wait(self, timeout=None):
                self._rc = 0
                return 0

            def kill(self):
                self.killed = True
                self._rc = -9

        dummy = _DummyProc()

        def _fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return dummy

        monkeypatch.setattr(mod.subprocess, "Popen", _fake_popen)

        url = mod.auto_configure_clone_tts()
        assert url == "http://127.0.0.1:9880/v1/audio/speech"
        assert mod.launch_clone_service() is True

        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        assert cmd[0] == str(fake_py)
        assert "f5_server.py" in cmd[1]
        assert "--host" in cmd and cmd[cmd.index("--host") + 1] == "127.0.0.1"
        assert "--port" in cmd and cmd[cmd.index("--port") + 1] == "9880"
        assert "--voices-dir" in cmd and Path(cmd[cmd.index("--voices-dir") + 1]).resolve() == vroot.resolve()
        if sys.platform == "win32":
            assert kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW

        # 退出回收子进程
        assert mod.stop_clone_service(timeout=1.0) is True
        assert dummy.terminated is True
        assert mod._CLONE_SERVER_PROC is None

        # 顺带校验 safety.py 冻结哈希
        digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
        assert digest == FROZEN_SAFETY_SHA
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)
