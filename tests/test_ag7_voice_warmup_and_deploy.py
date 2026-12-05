"""AG-7 专项测试：高频短句归一化与外置 LRU 缓存、异步无阻塞预热、deploy_release.ps1 预演/归档/回滚与 user_data 保护。"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from app.pet_shell.voice_player import VoicePlayer, normalize_phrase

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def _make_wav_bytes(frames: int = 800, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def _seed_voice_pack(data_dir: Path) -> Path:
    vroot = data_dir / "voices"
    pdir = vroot / "profiles" / "小狗"
    pdir.mkdir(parents=True, exist_ok=True)
    (vroot / "active.json").write_text(json.dumps({"id": "小狗"}, ensure_ascii=False), encoding="utf-8")
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "name": "小狗",
                "lines": {
                    "click": ["chat_wang.wav", "chat_za.wav"],
                    "greet": ["chat_lailai.wav"],
                    "bye": ["chat_baibai.wav"],
                },
                "texts": {
                    "好": "chat_ok.wav",
                    "汪": "chat_wang.wav",
                    "来来": "chat_lailai.wav",
                    "知道了": "chat_zhidao.wav",
                    "拜拜": "chat_baibai.wav",
                    "真好": "chat_zhenhao.wav",
                    "不": "chat_bu.wav",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    wav_raw = _make_wav_bytes()
    for fn in ("chat.wav", "chat_ok.wav", "chat_wang.wav", "chat_za.wav", "chat_lailai.wav", "chat_zhidao.wav", "chat_baibai.wav", "chat_zhenhao.wav", "chat_bu.wav"):
        (pdir / fn).write_bytes(wav_raw)
    return vroot


# 1. 短句归一化、高频台词库 0ms 命中、外置 LRU 缓存与未命中降级
def test_01_phrase_normalization_high_freq_bank_lru_cache_and_degrade(monkeypatch, tmp_path):
    monkeypatch.delenv("VOICE_TTS_URL", raising=False)
    assert normalize_phrase("  「好的」！！  ") == "好的"
    assert normalize_phrase("番茄钟到啦～～…") == "番茄钟到啦"

    _seed_voice_pack(tmp_path)
    vp = VoicePlayer(tmp_path, muted=False, lru_max_entries=10)
    played_files: list[str] = []
    monkeypatch.setattr(vp, "_play_wav_async", lambda wav: (played_files.append(wav.name), True)[1])

    # 高频短句（招呼 / 番茄钟 / 窗口 B 审批与导出反馈）均 0ms 命中 phrase_bank
    for phrase in ("  你好呀！！ ", "「已确认放行」", "已拒绝！", "已导出脱敏报告~", "番茄钟到啦！", "拜拜~~"):
        res = vp.play_or_synthesize(phrase)
        assert res["ok"] is True and res["played"] is True and res["hit_kind"] == "phrase_bank"

    # 新句未命中 -> 异步合成写入外置 user_data/.voice_cache/phrase_lru/ -> 第二次 0ms 命中 lru_cache
    synth_done = threading.Event()
    wav_bytes = _make_wav_bytes(1200)

    def _fake_synth(_txt: str) -> bytes:
        synth_done.set()
        return wav_bytes

    r_miss = vp.play_or_synthesize("这是一句全新的专属台词测试！", synthesize_fn=_fake_synth)
    assert r_miss["ok"] is True and r_miss["hit_kind"] == "async_synth"
    assert synth_done.wait(timeout=3.0)
    # 等待写盘完成
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        hit_p, hit_k = vp.lookup_cached_wav("这是一句全新的专属台词测试")
        if hit_k == "lru_cache" and hit_p is not None:
            break
        time.sleep(0.02)
    r_lru = vp.play_or_synthesize("  这是一句全新的专属台词测试？ ")
    assert r_lru["ok"] is True and r_lru["played"] is True and r_lru["hit_kind"] == "lru_cache"
    assert vp.lru_dir.is_dir() and str(vp.lru_dir).startswith(str(tmp_path.resolve()))

    # LRU 上限淘汰（超过 10 条自动清理最旧文件）
    for idx in range(14):
        saved = vp.store_cached_wav(f"动态短句缓存测试序号{idx}", wav_bytes)
        assert saved is not None
    assert len(list(vp.lru_dir.glob("lru_*.wav"))) <= 10

    # 无 F5 时未命中必须调用 Windows 原生语音精确朗读，而不是播固定音效
    native_calls: list[str] = []
    monkeypatch.setattr(vp, "speak_system_exact", lambda text: (native_calls.append(text), True)[1])
    r_deg = vp.play_or_synthesize("完全陌生的一长段未缓存句子内容", synthesize_fn=None)
    assert r_deg["ok"] is True and r_deg["played"] is True and r_deg["hit_kind"] == "system_speech"
    assert native_calls == ["完全陌生的一长段未缓存句子内容"]

    m = vp.metrics()
    assert m["bank_hits"] >= 6 and m["lru_hits"] >= 1 and m["system_speech_hits"] >= 1
    assert 0.0 < m["cache_hit_rate"] <= 1.0


# 2. 冷启动后台异步预热（不阻塞主线程 + 失败自动回退离线降级）
def test_02_async_voice_warmup_non_blocking_and_fallback(tmp_path):
    _seed_voice_pack(tmp_path)
    vp = VoicePlayer(tmp_path)

    gate = threading.Event()
    t0 = time.perf_counter()
    th = vp.start_async_warmup(lambda: (gate.wait(0.25), True)[1])
    call_elapsed = time.perf_counter() - t0
    assert call_elapsed < 0.15, "异步预热绝不可阻塞调用线程"
    gate.set()
    th.join(timeout=3.0)
    m = vp.metrics()
    assert m["warmup_state"] == "ready" and m["warmup_fallback"] is False and m["warmup_ms"] is not None

    # 预热异常时自动回退 fallback，不抛未捕获异常
    vp2 = VoicePlayer(tmp_path)
    th2 = vp2.start_async_warmup(lambda: (_ for _ in ()).throw(RuntimeError("cuda unavailable")))
    th2.join(timeout=3.0)
    m2 = vp2.metrics()
    assert m2["warmup_state"] == "fallback" and m2["warmup_fallback"] is True


# 3. deploy_release.ps1 编码校验、-DryRun 预演、旧版 v2.9 归档、user_data 零破坏与 -Rollback 回滚
def test_03_deploy_release_ps1_dryrun_archive_userdata_protection_and_rollback(tmp_path):
    ps1 = REPO_ROOT / "scripts" / "deploy_release.ps1"
    raw = ps1.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "deploy_release.ps1 必须为 UTF-8 with BOM"
    assert b"\r" not in raw, "deploy_release.ps1 必须为 LF 换行"

    if sys.platform != "win32":
        return

    src_dir = tmp_path / "src_release"
    target_dir = tmp_path / "official_run"
    data_dir = tmp_path / "user_data"
    archive_root = tmp_path / "archive"
    shortcut_file = tmp_path / "desktop" / "礼貌小狗 Next.lnk"

    src_dir.mkdir(parents=True)
    target_dir.mkdir(parents=True)
    (data_dir / "logs").mkdir(parents=True)

    # 模拟新版产物与旧版 v2.9 程序 + 受保护的 user_data 审计日志与配置
    new_exe_bytes = b"MZ-NEW-POLITE-PUPPY-NEXT-AG7"
    old_exe_bytes = b"MZ-OLD-V29-POLITE-PUPPY"
    (src_dir / "PolitePuppyNext.exe").write_bytes(new_exe_bytes)
    (src_dir / "README_NEXT.txt").write_text("v4.2+", encoding="utf-8")
    (target_dir / "PolitePuppy.exe").write_bytes(old_exe_bytes)
    (target_dir / "old_v29.cfg").write_text("v2.9", encoding="utf-8")

    audit_file = data_dir / "logs" / "promise_write_audit.jsonl"
    audit_sentinel = '{"schema_version":"ag4c.v1","prev_hash":"GENESIS"}\n'
    audit_file.write_text(audit_sentinel, encoding="utf-8")

    # 3a. -DryRun 预演：0 文件变更、0 归档写入
    p_dry = subprocess.run(
        [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ps1),
            "-SourceDir", str(src_dir),
            "-TargetDir", str(target_dir),
            "-DataDir", str(data_dir),
            "-ArchiveRoot", str(archive_root),
            "-ShortcutPath", str(shortcut_file),
            "-DryRun",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert p_dry.returncode == 0, f"DryRun 失败: {p_dry.stdout}\n{p_dry.stderr}"
    assert "DryRun" in p_dry.stdout
    assert (target_dir / "PolitePuppy.exe").is_file()
    assert not (target_dir / "PolitePuppyNext.exe").exists()
    assert not archive_root.exists()
    assert audit_file.read_text(encoding="utf-8") == audit_sentinel

    # 3b. 安全拦截：TargetDir 指向 user_data 必须被拒绝
    p_guard = subprocess.run(
        [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ps1),
            "-SourceDir", str(src_dir),
            "-TargetDir", str(data_dir),
            "-DataDir", str(data_dir),
            "-ArchiveRoot", str(archive_root),
            "-SkipShortcut",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert p_guard.returncode != 0
    assert audit_file.read_text(encoding="utf-8") == audit_sentinel

    # 3c. 正式部署：旧版移入 archive/v2.9_*/ + manifest.json，新版 SHA-256 校验，捷径更新，user_data 零破坏
    p_dep = subprocess.run(
        [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ps1),
            "-SourceDir", str(src_dir),
            "-TargetDir", str(target_dir),
            "-DataDir", str(data_dir),
            "-ArchiveRoot", str(archive_root),
            "-ShortcutPath", str(shortcut_file),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert p_dep.returncode == 0, f"正式部署失败: {p_dep.stdout}\n{p_dep.stderr}"
    assert (target_dir / "PolitePuppyNext.exe").read_bytes() == new_exe_bytes
    assert not (target_dir / "PolitePuppy.exe").exists()
    assert shortcut_file.is_file()
    assert audit_file.read_text(encoding="utf-8") == audit_sentinel

    archives = sorted(archive_root.glob("v2.9_*"))
    assert len(archives) == 1
    manifest = json.loads((archives[0] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["file_count"] == 2
    assert manifest["files"]["PolitePuppy.exe"] == hashlib.sha256(old_exe_bytes).hexdigest()

    # 3d. -Rollback 一键回滚：恢复旧版 PolitePuppy.exe，user_data 依旧完好无损
    p_rb = subprocess.run(
        [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ps1),
            "-TargetDir", str(target_dir),
            "-DataDir", str(data_dir),
            "-ArchiveRoot", str(archive_root),
            "-ShortcutPath", str(shortcut_file),
            "-Rollback",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert p_rb.returncode == 0, f"回滚失败: {p_rb.stdout}\n{p_rb.stderr}"
    assert (target_dir / "PolitePuppy.exe").read_bytes() == old_exe_bytes
    assert not (target_dir / "PolitePuppyNext.exe").exists()
    assert audit_file.read_text(encoding="utf-8") == audit_sentinel

    # safety.py 零改动复核
    assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA
