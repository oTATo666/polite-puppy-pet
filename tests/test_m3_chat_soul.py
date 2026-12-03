"""AG-1B · 紧凑桌宠窗、千逐三态聊天、隐私路由铁律、提示词隔离与语音降级测试。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.assistant.collectors import usage_collector
from app.core import config, db, paths
from app.pet_shell.bridge import DEFAULT_PET_SIZE_PRESET, PET_SIZE_PRESETS, PetBridge
from app.pet_shell.chat_engine import ChatEngine, split_bubbles
from app.pet_shell.runtime import DEFAULT_PET_SIZE
from app.pet_shell.voice_player import VoicePlayer


def _make_voice_pack(data_dir: Path) -> None:
    vdir = data_dir / "voices" / "小狗"
    vdir.mkdir(parents=True, exist_ok=True)
    # 写入最小占位 wav 文件用于匹配测试（实际播放只在真实 Windows 音频设备上异步触发）
    (vdir / "chat_ok.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    (vdir / "chat_wang.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    (vdir / "manifest.json").write_text(
        json.dumps({"id": "小狗", "texts": {"好": "chat_ok.wav", "汪": "chat_wang.wav"}}, ensure_ascii=False),
        encoding="utf-8",
    )


# ---------------- 1. 窗口 A 默认紧凑尺寸与三档持久化 ----------------

def test_pet_window_compact_default_and_size_preset_persistence(tmp_path):
    assert 200 <= DEFAULT_PET_SIZE[0] <= 230 and DEFAULT_PET_SIZE[0] == DEFAULT_PET_SIZE[1]
    assert PET_SIZE_PRESETS == {"small": 180, "medium": 220, "large": 280}

    data_dir = tmp_path / "ud"
    resized: list[int] = []
    b1 = PetBridge(data_dir, on_pet_resize=lambda px: resized.append(px))
    assert b1.get_state()["pet_size_preset"] == DEFAULT_PET_SIZE_PRESET
    assert b1.get_state()["pet_size_px"] == 220

    # 切到小档 180 并验证即时回调与 config.json 持久化
    res_s = b1.set_pet_size("small")
    assert res_s["ok"] is True and res_s["size_px"] == 180
    assert resized == [180]

    # 切到大档 280 并模拟重启恢复
    res_l = b1.set_pet_size("large")
    assert res_l["ok"] is True and res_l["size_px"] == 280
    assert resized == [180, 280]

    persisted = config.load_config(paths.config_path(data_dir))
    assert persisted["pet_window"]["size_preset"] == "large"

    b2 = PetBridge(data_dir)
    assert b2.get_state()["pet_size_preset"] == "large"
    assert b2.get_state()["pet_size_px"] == 280

    # 非法档位被拒绝
    assert b2.set_pet_size("huge")["ok"] is False


# ---------------- 2. || 分条渲染与对话事件只记元数据不写正文 ----------------

def test_chat_bubbles_split_and_event_logs_metadata_only(tmp_path):
    assert split_bubbles("第一条||第二条||第三条||第四条被截断") == ["第一条", "第二条", "第三条"]

    data_dir = tmp_path / "ud"
    secret_body = "绝密聊天正文_绝不能进日报事件表_XYZ98765"

    def fake_call(tier: str, messages: list, timeout: float):
        return ("好||记下了||马上办||多余第四条", {"prompt_tokens": 12, "completion_tokens": 8})

    engine = ChatEngine(data_dir, tier_call_fn=fake_call)
    res = engine.send(secret_body, form="academy")
    assert res["ok"] is True
    assert res["bubbles"] == ["好", "记下了", "马上办"]
    assert res["route"] == "cloud" and res["tier"] == "T2"
    assert res["show_cloud_badge"] is True

    conn = db.init_db(paths.db_path(data_dir))
    try:
        # events 表只存 usage.call 元数据，严禁出现聊天正文或回复正文
        ev_rows = conn.execute("SELECT event_type, meta_json FROM events WHERE event_type='usage.call'").fetchall()
        assert len(ev_rows) == 1
        meta_raw = ev_rows[0]["meta_json"]
        assert secret_body not in meta_raw
        assert "马上办" not in meta_raw
        meta = json.loads(meta_raw)
        assert meta["route"] == "cloud" and meta["form"] == "academy"
        assert "latency_ms" in meta and "fallback" in meta

        # 与夜间日报 usage_collector 统计直通
        now_utc = datetime.now(timezone.utc)
        summary = usage_collector.summarize(conn, now_utc - timedelta(minutes=5), now_utc + timedelta(minutes=5))
        assert summary["has_data"] is True
        assert summary["cloud_count"] == 1
        assert summary["total_calls"] == 1
    finally:
        conn.close()


# ---------------- 3. slugger（妙然）形态强制拦截云端路由 ----------------

def test_slugger_form_blocks_cloud_routing(tmp_path):
    data_dir = tmp_path / "ud"
    seen_tiers: list[str] = []

    def spy_call(tier: str, messages: list, timeout: float):
        seen_tiers.append(tier)
        return ("中中中||本地搞定", {"prompt_tokens": 10, "completion_tokens": 5})

    engine = ChatEngine(data_dir, tier_call_fn=spy_call)
    prof = engine.role_profile("slugger")
    assert prof["cloud_allowed"] is False and prof["tier"] == "local"

    res = engine.send("帮我看看今天日程", form="slugger")
    assert res["ok"] is True
    assert seen_tiers == ["local"], f"slugger 形态绝不允许调用云端，实际调用：{seen_tiers}"
    assert res["route"] == "local" and res["tier"] == "T1"


# ---------------- 4. 补齐 36 项坏样本第 8 项：诺言数据 0 次出现在 LLM 提示词 ----------------

def test_llm_prompt_never_contains_promise_quota_or_pending_approvals(tmp_path):
    """坏样本 #8（诺言数据隔离）：用模拟 LLM 捕获完整提示词，断言额度与待审批数据 0 次出现。"""
    data_dir = tmp_path / "ud"
    # 即使 user_data/reports 中存在含诺言额度与待审批数据的日报，也绝不得被拼入 LLM 提示词
    promise_markers = [
        "PROMISE_QUOTA_SECRET_8899",
        "PENDING_APPROVAL_CARD_DEADLINE_7766",
        "待审批 2 项",
        "AI 额度",
    ]
    reports_dir = data_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-12-02.md").write_text(
        "# 日报\n" + "\n".join(promise_markers) + "\n", encoding="utf-8"
    )

    captured_prompts: list[str] = []

    def capture_llm(tier: str, messages: list, timeout: float):
        captured_prompts.append(json.dumps(messages, ensure_ascii=False))
        return ("好||收到", {"prompt_tokens": 20, "completion_tokens": 4})

    engine = ChatEngine(data_dir, tier_call_fn=capture_llm)
    for form in ("academy", "miko", "slugger"):
        res = engine.send("今天状态怎么样？", form=form)
        assert res["ok"] is True

    assert len(captured_prompts) == 3
    all_prompt_text = "\n".join(captured_prompts)
    for marker in promise_markers:
        assert marker not in all_prompt_text, f"诺言数据泄漏进 LLM 提示词：{marker}"


# ---------------- 5. 无 Ollama / 无密钥优雅降级 + 快捷指令 + 短句语音静音 ----------------

def test_offline_no_ollama_no_key_graceful_degrade_and_slash_commands(tmp_path, monkeypatch):
    monkeypatch.delenv("PUPPY_API_KEY", raising=False)
    data_dir = tmp_path / "ud"
    _make_voice_pack(data_dir)

    engine = ChatEngine(data_dir, probe_fn=lambda _url, _to: False)
    status = engine.model_status()
    assert status["local_online"] is False
    assert status["cloud_configured"] is False
    assert status["offline"] is True

    vp = VoicePlayer(data_dir, muted=True)
    assert vp.match(["好", "没事"]) is not None
    assert vp.play_for_reply(["好"]) is None  # 静音时不播

    bridge = PetBridge(data_dir, chat_engine=engine, voice_player=vp)
    # 离线发普通消息：优雅回落 T0，不抛异常
    r_chat = bridge.chat_send("你好呀")
    assert r_chat["ok"] is True
    assert r_chat["tier"] == "T0" and r_chat["fallback"] is True
    assert len(r_chat["bubbles"]) >= 1

    # 离线发内置快捷指令：/日报 /验包 /切换形态 全部可用
    assert bridge.chat_send("/日报")["action"] == "open_tab"
    assert bridge.chat_send("/验包")["tab"] == "verify"
    r_sw = bridge.chat_send("/切换形态 slugger")
    assert r_sw["ok"] is True and r_sw["form"] == "slugger"

    # 语音静音开关持久化
    assert bridge.set_voice_muted(True)["muted"] is True
    assert config.load_config(paths.config_path(data_dir))["voice"]["muted"] is True


# ---------------- 6. safety.py 冻结哈希与语音包绝不入 repo 守卫 ----------------

def test_safety_py_frozen_sha_intact_and_no_voices_in_repo():
    repo_root = Path(__file__).resolve().parents[1]
    safety_file = repo_root / "puppy_agent" / "core" / "safety.py"
    digest = hashlib.sha256(safety_file.read_bytes()).hexdigest()
    assert digest == "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"

    # 确保 18 条短句语音只放外置 user_data/voices/，绝未混入 repo/
    repo_wavs = [p for p in repo_root.rglob("*.wav") if ".venv" not in p.parts]
    assert repo_wavs == [], f"repo 内禁止存在语音 wav 文件：{repo_wavs}"
