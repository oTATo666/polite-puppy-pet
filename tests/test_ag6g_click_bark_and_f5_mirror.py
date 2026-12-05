"""AG-6g 专项测试：点小狗/菜单/快捷键 0ms 秒播真小狗短句 + HF 镜像与离线直载 + 预热期不哑巴兜底。"""
from __future__ import annotations

import hashlib
import json
import sys
import wave
from pathlib import Path

from app.pet_shell import legacy_host
from app.pet_shell.bridge import PetBridge
from app.pet_shell.voice_player import VoicePlayer

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def _write_wav(path: Path, frames: int = 800, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)
    return path


def _seed_v29_voice_profile(data_dir: Path) -> Path:
    vroot = data_dir / "voices"
    pdir = vroot / "profiles" / "小狗"
    pdir.mkdir(parents=True, exist_ok=True)
    (vroot / "active.json").write_text(json.dumps({"id": "小狗"}, ensure_ascii=False), encoding="utf-8")
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "name": "小狗",
                "strict": False,
                "lines": {
                    "click": ["chat_wang.wav", "chat_za.wav"],
                    "greet": ["chat_lailai.wav"],
                    "bye": ["chat_baibai.wav"],
                },
                "texts": {"汪": "chat_wang.wav", "来来": "chat_lailai.wav"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for fn in ("chat.wav", "chat_wang.wav", "chat_za.wav", "chat_lailai.wav", "chat_baibai.wav", "ref.wav"):
        _write_wav(pdir / fn)
    return vroot


def test_01_voice_player_click_round_robin_and_mute(monkeypatch, tmp_path):
    """点击桌宠/快捷语音轮播外置 profiles/小狗/ lines.click + greet，并遵循静音开关。"""
    _seed_v29_voice_profile(tmp_path)
    vp = VoicePlayer(tmp_path, muted=False)
    played: list[str] = []
    monkeypatch.setattr(vp, "_play_wav_async", lambda wav: (played.append(wav.name), setattr(vp, "_last_played", wav.name), True)[2])

    r1 = vp.play_pet_click("click")
    r2 = vp.play_pet_click("click")
    r3 = vp.play_pet_click("greet")
    assert r1["ok"] is True and r1["played"] is True and r1["file"] in ("chat_wang.wav", "chat_za.wav")
    assert r2["ok"] is True and r2["played"] is True and r2["file"] != r1["file"]
    assert r3["ok"] is True and r3["played"] is True and r3["file"] in ("chat_lailai.wav", "chat_wang.wav", "chat_za.wav")
    assert len(played) == 3

    # 静音开关生效：不播音且返回 muted=True
    vp.set_muted(True)
    r_muted = vp.play_pet_click("click")
    assert r_muted["ok"] is True and r_muted["played"] is False and r_muted["muted"] is True
    assert len(played) == 3


def test_02_bridge_pet_bark_and_pet_html_hooks(monkeypatch, tmp_path):
    """PetBridge.pet_bark 暴露给窗口 A，pet.html 具备左键防误触、右键「叫一声」与空格/V 快捷键。"""
    _seed_v29_voice_profile(tmp_path)
    bridge = PetBridge(tmp_path)
    monkeypatch.setattr(bridge.voice, "_play_wav_async", lambda wav: True)
    res = bridge.pet_bark("click")
    assert res["ok"] is True and res["played"] is True and res["file"].endswith(".wav")

    html = (REPO_ROOT / "app" / "pet_shell" / "ui" / "pet.html").read_text(encoding="utf-8")
    assert "pet_bark" in html
    assert "叫一声（快捷语音）" in html
    assert 'e.code === "Space"' in html
    assert "draggedSinceDown" in html


def test_03_f5_hf_mirror_env_and_warming_fallback_never_silent(monkeypatch, tmp_path):
    """F5 启动环境注入 HF_ENDPOINT=https://hf-mirror.com，预热期聊天立即走真小狗 wav 兜底绝不静默。"""
    _seed_v29_voice_profile(tmp_path)
    fake_py = tmp_path / "voice-clone-env" / "Scripts" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_bytes(b"MZ")

    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.delenv("VOICE_TTS_URL", raising=False)
    mod = legacy_host.load_legacy_module(tmp_path, force_reload=True)
    try:
        monkeypatch.setattr(mod, "clone_python", lambda: fake_py)
        monkeypatch.setattr(mod, "_port_listening", lambda h, p: False)
        captured: dict = {}

        class _Dummy:
            pid = 9999
            def poll(self):
                return None
            def terminate(self):
                pass
            def wait(self, timeout=None):
                return 0

        monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **kw: (captured.update(cmd=cmd, kw=kw), _Dummy())[1])
        assert mod.launch_clone_service() is True
        assert captured["kw"]["env"].get("HF_ENDPOINT") == "https://hf-mirror.com"
        mod.stop_clone_service(timeout=0.5)

        # F5 预热中（is_server_ready=False）：SpeechEngine.speak 绝不吞声，立即回落真小狗原声 pack-fallback
        speech = mod.SpeechEngine()
        speech.pack.auto_pick("小狗")
        try:
            monkeypatch.setattr(speech.clone, "ready", lambda: True)
            monkeypatch.setattr(speech.clone, "is_server_ready", lambda: False)
            monkeypatch.setattr(speech.pack, "play_text", lambda p: (True, 0.45))
            monkeypatch.setattr(speech.pack, "play", lambda b, t="": (True, 0.40))
            monkeypatch.setattr(mod, "launch_clone_service", lambda force=False: True)
            out = speech.speak("这是一句在预热期间发出的测试聊天内容")
            assert out["ok"] is True and out["engine"] == "pack-fallback"
        finally:
            speech.shutdown()

        # 核查 start_f5_voice.ps1 含镜像配置且 safety.py 冻结哈希未动
        ps1 = (REPO_ROOT / "scripts" / "start_f5_voice.ps1").read_text(encoding="utf-8-sig")
        assert "https://hf-mirror.com" in ps1
        assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)
