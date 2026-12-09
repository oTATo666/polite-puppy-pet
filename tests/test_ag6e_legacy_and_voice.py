"""AG-6e 深度体检修复测试：冻结态 200 OK、本地大脑、super_pack、外置语音包与三层发声链。"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import wave
from pathlib import Path
from urllib.parse import urlsplit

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


def _seed_external_voices(data_dir: Path) -> Path:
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
                "lines": {"greet": ["chat_ok.wav"]},
                "texts": {"好": "chat_ok.wav", "汪": "chat_wang.wav"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for fn in ("chat.wav", "chat_ok.wav", "chat_wang.wav", "ref.wav"):
        _write_silence_wav(pdir / fn)
    return vroot


# ---------------- 1. 模拟冻结态 sys.frozen=True + sys._MEIPASS -> 全部核心路由 200 OK ----------------

def test_01_frozen_mode_meipass_legacy_server_200_ok_and_super_pack(monkeypatch, tmp_path):
    data_dir = tmp_path / "frozen_ud"
    _seed_external_voices(data_dir)
    fake_exe_dir = tmp_path / "isolated_exe_dir"
    fake_exe_dir.mkdir(parents=True)
    fake_exe = fake_exe_dir / "PolitePuppyNext.exe"
    fake_exe.write_bytes(b"MZ")

    # 模拟 PyInstaller 6 --onedir 冻结态：_MEIPASS = repo 根（含 legacy_v29/ 与 addons/super_pack/），exe 目录无任何静态资产
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(REPO_ROOT), raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    host = legacy_host.LegacyV29Host(data_dir)
    try:
        # 强制重载以模拟全新冻结态进程初始化
        mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
        assert mod.ROOT == (REPO_ROOT / "legacy_v29").resolve()
        assert mod.INDEX_FILE.is_file()
        assert mod.UI_FX_CSS.is_file()
        assert mod.UI_FX_JS.is_file()

        # 启动真实 LocalServer（单测不拉起真实外部 F5 子进程）
        base_url = host.start(auto_start_clone=False)
        token = host.api_token
        port = urlsplit(base_url).port
        assert port and port > 0

        for route, need_tok in (
            ("/", False),
            ("/ui_fx.css", False),
            ("/ui_fx.js", False),
            ("/api/brain", True),
            ("/api/models", True),
            ("/api/voices", True),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                hdrs = {"X-Puppy-Token": token} if need_tok else {}
                conn.request("GET", route, headers=hdrs)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                assert resp.status == 200, f"冻结态 {route} 期望 200，实得 {resp.status}: {body[:200]}"
                if route == "/api/brain":
                    bj = json.loads(body)
                    assert bj["ok"] is True and bj["keywords"] > 0
                elif route == "/api/voices":
                    vj = json.loads(body)
                    assert vj["ok"] is True and vj["active"] == "小狗"
                    assert any(v["id"] == "小狗" for v in vj["voices"])
            finally:
                conn.close()

        # 验证 addons/super_pack/ 在冻结态下正确挂载
        slot = mod._super_slot()
        assert slot is not None and slot.installed is True, f"super_pack 挂载失败: {slot.status() if slot else None}"

        # 验证 pywebview.api.chat 在冻结态下能命中本地大脑并返回非空结构化答复
        api = host.create_window_api()
        chat_res = api.chat({"messages": [{"role": "user", "content": "你好"}]})
        assert isinstance(chat_res, dict) and chat_res.get("ok") is True and str(chat_res.get("reply") or "").strip()
    finally:
        host.stop()
        # 恢复正常开发态缓存模块，避免污染后续测试
        sys.modules.pop("_ppn_legacy_v29_main", None)


# ---------------- 2. 外置语音目录绑定（active.json + profiles/小狗/ + f5_server/voice_identity） ----------------

def test_02_external_voice_pack_binding_and_f5_voices_dir(monkeypatch, tmp_path):
    data_dir = tmp_path / "ud_voice"
    vroot = _seed_external_voices(data_dir)
    mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
    try:
        assert mod.voices_dir() == vroot.resolve()
        assert mod.active_voice_profile()["id"] == "小狗"
        vp_list = mod.list_voice_profiles()
        assert vp_list["ok"] is True and vp_list["active"] == "小狗"
        assert len(vp_list["voices"]) == 1 and vp_list["voices"][0]["id"] == "小狗"

        pack = mod.VoicePack()
        assert pack.auto_pick("小狗") == "小狗"
        hit = pack.match_text("好")
        assert hit is not None and hit.name == "chat_ok.wav"

        # 验证 f5_server.py 与 voice_identity.py 正确识别 PUPPY_VOICES_DIR
        monkeypatch.setenv("PUPPY_VOICES_DIR", str(vroot))
        tools_dir = str(REPO_ROOT / "legacy_v29" / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import f5_server
        import voice_identity

        voice_identity.set_voices_dir(vroot)
        assert f5_server.voices_root() == vroot.resolve()
        prof = f5_server.active_profile()
        assert prof.get("_id") == "小狗" and Path(prof.get("_ref", "")).is_file()
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)


# ---------------- 3. 三层发声链（0ms 短句 -> 本地 F5-TTS -> 明确诊断，绝不系统语音）与 F5 子进程回收 ----------------

def test_03_three_layer_voice_chain_and_f5_subprocess_cleanup(monkeypatch, tmp_path):
    data_dir = tmp_path / "ud_chain"
    _seed_external_voices(data_dir)
    mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
    try:
        monkeypatch.setattr(mod, "_voice_consent_required", lambda: False)
        speech = mod.SpeechEngine()
        speech.pack.auto_pick("小狗")
        speech.clone_always = True
        try:
            assert speech.allow_sapi_fallback is False
            assert speech.sapi_enabled is False
            assert not hasattr(speech, "_sapi_speak")
            # 1) 第 1 层：命中短句 → pack-text 0ms 播报
            monkeypatch.setattr(speech.pack, "play_text", lambda p: (True, 0.35))
            r1 = speech.speak("好")
            assert r1["ok"] is True and r1["engine"] == "pack-text"

            # 2) 第 2 层：本地 F5-TTS 克隆在线 → engine 必须为 f5_tts
            monkeypatch.setattr(speech.clone, "ready", lambda: True)
            monkeypatch.setattr(speech.clone, "is_server_ready", lambda: True)
            monkeypatch.setattr(speech.clone, "speak", lambda t: {"ok": True, "engine": "clone", "voice": "小狗", "duration": 1.2})
            r2 = speech.speak("这是一句全新的任意对话内容测试")
            assert r2["ok"] is True and r2["engine"] == "f5_tts"

            # 3) F5 失败 → 只返回明确诊断，绝不播放 Windows 系统语音
            monkeypatch.setattr(speech.clone, "speak", lambda t: {"ok": False, "message": "timeout"})
            r3 = speech.speak("另一句测试真小狗原声兜底回落的对话内容")
            assert r3["ok"] is False and r3["silent"] is True and r3["engine"] == "unavailable"
            assert "一键重启" in r3["message"]

            # 即使没有短句包，也绝不触发系统机械音
            speech.pack.name = ""
            r4 = speech.speak("再测一次无短句包时绝不触发系统机械音")
            assert r4["ok"] is False and r4["silent"] is True and r4["engine"] == "unavailable"
            assert "一键重启" in r4["message"]
        finally:
            speech.shutdown()

        # F5 独立子进程优雅回收验证
        dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        mod._CLONE_SERVER_PROC = dummy
        assert mod.stop_clone_service(timeout=2.0) is True
        assert dummy.poll() is not None
        assert mod._CLONE_SERVER_PROC is None
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)


# ---------------- 4. start_f5_voice.ps1 + 全量 .ps1 编码语法 + repo 零 wav + safety.py 冻结 ----------------

def test_04_start_f5_ps1_bom_lf_zero_repo_wavs_and_safety_frozen():
    ps_files = sorted((REPO_ROOT / "scripts").glob("*.ps1"))
    assert any(p.name == "start_f5_voice.ps1" for p in ps_files)
    for ps in ps_files:
        raw = ps.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f"{ps.name} 必须为 UTF-8 with BOM"
        assert b"\r" not in raw, f"{ps.name} 必须为 LF 换行"

    if sys.platform == "win32":
        check_cmd = (
            f"Get-ChildItem '{REPO_ROOT / 'scripts'}' -Filter '*.ps1' | ForEach-Object {{"
            "$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$t,[ref]$e);"
            "if($e.Count -gt 0){ Write-Output ($_.Name + ':' + $e.Count) }}"
        )
        p = subprocess.run(["powershell", "-NoProfile", "-Command", check_cmd], capture_output=True, text=True, check=False)
        assert p.returncode == 0 and p.stdout.strip() == "", f"PS 5.1 解析错误：{p.stdout} {p.stderr}"

    f5_ps = (REPO_ROOT / "scripts" / "start_f5_voice.ps1").read_text(encoding="utf-8-sig")
    assert "127.0.0.1" in f5_ps
    assert "pip install" not in f5_ps.lower()

    # repo/ 内绝不允许存在任何 .wav / .mp3 音频
    for ext in ("*.wav", "*.mp3"):
        found = [p for p in REPO_ROOT.rglob(ext) if ".venv" not in p.parts]
        assert found == [], f"repo/ 禁止包含音频文件：{found[:3]}"

    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == FROZEN_SAFETY_SHA
