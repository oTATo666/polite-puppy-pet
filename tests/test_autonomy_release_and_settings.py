"""自主放权、高危独立确认、四页设置与动态语音回归测试。"""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

from app.pet_shell import legacy_host
from app.pet_shell.voice_player import VoicePlayer

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def test_default_release_strict_lock_and_independent_high_risk_confirmation(monkeypatch, tmp_path):
    data_dir = tmp_path / "ud_policy"
    mod = legacy_host.load_legacy_module(data_dir, force_reload=True)
    try:
        assert str(mod.TOOL_CFG_FILE).startswith(str(data_dir.resolve()))
        assert str(mod._V2_CFG_PATH).startswith(str(data_dir.resolve()))
        cfg = mod._v2_cfg_load()
        assert cfg["strict_safety_mode"] is False
        assert "只读不改" not in cfg["persistent_constraints"]
        assert cfg["pc_killswitch"] is False

        state = mod.tool_state()
        perf = mod.perf_sleep_pc.perf_status()
        if sys.platform == "win32":
            assert perf["rss_mb"] > 0
        started = time.perf_counter()
        skills = mod._v2_skills_list()
        assert skills["ok"] is True
        assert isinstance(skills["skills"], list) and isinstance(skills["plugins"], list)
        assert time.perf_counter() - started < 5.0
        ordinary = [t for t in state["tools"] if t.get("tier") == "ordinary"]
        assert {t["name"] for t in ordinary} == {
            "sys_info", "screenshot", "open_app", "open_url",
            "volume", "open_path", "clipboard_read",
        }
        assert all(t["enabled"] for t in ordinary)
        assert next(t for t in state["tools"] if t["name"] == "lock_screen")["enabled"] is False
        assert {r["id"] for r in state["high_risk_capabilities"]} >= {
            "lock_screen", "file_delete_overwrite", "terminal_commands",
            "system_settings", "external_write",
        }

        # 普通日常能力不再被当前角色白名单挡掉
        token = mod._v2_role_token("academy")
        assert {"pc_screenshot", "pc_open_url", "pc_volume", "pc_clipboard_read"} <= token.allowed_tools

        # 高危类别的独立授权会映射到真实 Agent 工具，但仍需 SafetyGate 确认
        mod.save_tool_config({"high_risk_switches": {
            "file_delete_overwrite": True,
            "external_write": True,
        }})
        high_token = mod._v2_role_token("academy")
        assert {"fs_write", "fs_delete", "msg_send"} <= high_token.allowed_tools

        # 高危锁屏独立开启后，第一次调用只返回确认，第二次才执行
        mod.save_tool_config({"high_risk_switches": {"lock_screen": True}})
        calls: list[str] = []
        monkeypatch.setitem(mod.TOOL_RUNNERS, "lock_screen", lambda _args: (calls.append("lock"), "fake lock")[1])
        first = mod.run_tool("lock_screen", {}, confirm=False, source="test")
        assert first.get("need_confirm") is True and calls == []
        second = mod.run_tool("lock_screen", {}, confirm=True, source="test")
        assert second.get("ok") is True and calls == ["lock"]

        # 严格保护一键锁回只读；关闭后普通能力全部恢复，高危锁屏仍保持独立状态
        mod._v2_cfg_set({"strict_safety_mode": True})
        locked = mod.tool_state()
        assert locked["strict_safety_mode"] is True
        locked_enabled = {t["name"] for t in locked["tools"] if t["enabled"]}
        assert locked_enabled == {"sys_info", "clipboard_read"}
        assert "只读不改" in mod._v2_cfg_load()["persistent_constraints"]

        mod._v2_cfg_set({"strict_safety_mode": False})
        released = mod.tool_state()
        assert released["strict_safety_mode"] is False
        assert all(t["enabled"] for t in released["tools"] if t.get("tier") == "ordinary")
        assert next(t for t in released["tools"] if t["name"] == "lock_screen")["enabled"] is True
    finally:
        sys.modules.pop("_ppn_legacy_v29_main", None)

    digest = hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest()
    assert digest == FROZEN_SAFETY_SHA


def test_settings_are_four_pages_and_async_skills_have_terminal_state():
    html = (REPO_ROOT / "legacy_v29" / "index.html").read_text(encoding="utf-8")
    assert '{ id: "control", label: "总控与放权"' in html
    assert '{ id: "character", label: "性格与外观"' in html
    assert '{ id: "memory", label: "记忆与技能"' in html
    assert '{ id: "advanced", label: "进阶与诊断"' in html
    assert 'label: "窗口"' not in html
    assert "目前 0 个外部技能" in html
    assert "读取超时：可点「刷新 / 热重载」重试" in html


def test_voice_player_free_text_returns_diagnostic_instead_of_system_speech(monkeypatch, tmp_path):
    monkeypatch.delenv("VOICE_TTS_URL", raising=False)
    monkeypatch.delenv("PUPPY_CLOUD_TTS_ENABLED", raising=False)
    vp = VoicePlayer(tmp_path, muted=False)
    assert not hasattr(vp, "speak_system_exact")
    text = "今天晚上十点零五分，我已经帮你打开网页了"
    result = vp.play_or_synthesize(text, synthesize_fn=None)
    assert result["ok"] is False and result["played"] is False
    assert result["hit_kind"] == "unavailable" and result["engine"] == "unavailable"
    assert "一键重启" in result["message"]
