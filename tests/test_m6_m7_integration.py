"""AG-3 · M6 外置曲库 MCI 播放桥接（无头 mock）与 M7 build_exe.ps1 打包配置完整性测试。"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.audio.mci_player import EMPTY_HINT, MciSongPlayer
from app.pet_shell.bridge import PetBridge


# ---------------- 1. M6 外置曲库空态提示与扫描 / 播放 / 暂停 / 恢复 / 立即打断 ----------------

def test_m6_empty_songs_dir_returns_friendly_hint_no_crash(tmp_path):
    player = MciSongPlayer(tmp_path / "ud", mci_fn=lambda _cmd: (0, ""))
    st = player.status()
    assert st["songs"] == []
    assert st["state"] == "idle"
    assert st["hint"] == EMPTY_HINT


def test_m6_mci_play_pause_resume_interrupt_and_pet_bubble(tmp_path):
    data_dir = tmp_path / "ud"
    songs_dir = data_dir / "songs"
    songs_dir.mkdir(parents=True, exist_ok=True)
    (songs_dir / "sing_ivory_tower.mp3").write_bytes(b"ID3-dummy-mp3")
    (songs_dir / "lullaby.wav").write_bytes(b"RIFF-dummy-wav")

    mci_log: list[str] = []
    bubbles: list[str] = []

    def fake_mci(cmd: str) -> tuple[int, str]:
        mci_log.append(cmd)
        return 0, ""

    player = MciSongPlayer(data_dir, mci_fn=fake_mci)
    bridge = PetBridge(data_dir, audio_player=player, on_pet_bubble=lambda msg: bubbles.append(msg))

    listed = bridge.list_songs()
    assert len(listed["songs"]) == 2
    assert listed["hint"] == ""

    # 播放第一首 → 触发 open + play + 桌宠唱歌气泡
    r_play = bridge.play_song("sing_ivory_tower.mp3")
    assert r_play["ok"] is True
    assert r_play["status"]["state"] == "playing"
    assert r_play["status"]["current"] == "sing_ivory_tower.mp3"
    assert any("正在唱" in b and "sing_ivory_tower" in b for b in bubbles)
    assert any(cmd.startswith("open ") and "type mpegvideo" in cmd for cmd in mci_log)
    assert any(cmd.startswith("play ") for cmd in mci_log)

    # 暂停 / 恢复
    assert bridge.pause_song()["ok"] is True
    assert bridge.audio_status()["state"] == "paused"
    assert bridge.resume_song()["ok"] is True
    assert bridge.audio_status()["state"] == "playing"

    # 随时切歌或立即停止打断
    assert bridge.play_song("lullaby.wav")["ok"] is True
    assert bridge.audio_status()["current"] == "lullaby.wav"
    assert bridge.stop_song()["ok"] is True
    assert bridge.audio_status()["state"] == "idle"
    assert any(cmd.startswith("stop ") for cmd in mci_log)
    assert any(cmd.startswith("close ") for cmd in mci_log)

    # 不存在曲目安全报错不崩溃
    assert bridge.play_song("nonexistent.mp3")["ok"] is False


# ---------------- 2. M7 build_exe.ps1 打包配置完整性与 -CheckOnly 回归 ----------------

def test_m7_build_exe_ps1_assets_exclusions_bom_lf_and_checkonly():
    repo_root = Path(__file__).resolve().parents[1]
    script = repo_root / "scripts" / "build_exe.ps1"
    raw = script.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "build_exe.ps1 必须带 UTF-8 BOM"
    assert b"\r\n" not in raw, "build_exe.ps1 必须保持 LF 行尾"

    text = raw.decode("utf-8-sig")
    for required in (
        "keyring.backends",
        "webview",
        "pystray",
        "imap_tools",
        "pptx",
        "app\\pet_shell\\ui",
        "app\\pet_shell\\defaults",
        "app\\core\\migrations",
        "app\\assistant\\verify_profiles",
        "legacy_v29",
        "SHA256SUMS.txt",
        "*.wav",
        "*.mp3",
    ):
        assert required in text, f"build_exe.ps1 缺少必需声明：{required}"

    proc = subprocess.run(
        ["powershell.exe", "-ExecutionPolicy", "Bypass", "-File", str(script), "-CheckOnly"],
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "CheckOnly" in proc.stdout or "-CheckOnly" in proc.stdout
