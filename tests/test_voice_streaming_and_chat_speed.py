"""流式双线程语音抢播、即时打断（Barge-in）、NFE 档位设置与日常闲聊提速专项测试。"""
from __future__ import annotations

import hashlib
import io
import json
import threading
import time
import wave
from pathlib import Path

from app.pet_shell.bridge import PetBridge
from app.pet_shell.chat_engine import CASUAL_CHAT_MAX_TOKENS, ChatEngine, is_tool_or_query_request
from app.pet_shell.voice_player import (
    DEFAULT_NFE_STEP,
    DEFAULT_SPEED,
    StreamSentenceChunker,
    VoicePlayer,
    split_speech_chunks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def _make_wav(duration_s: float = 0.12, sr: int = 24000) -> bytes:
    frames = max(1, int(duration_s * sr))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def test_stream_sentence_chunker_first_grab_and_next_limits():
    chunker = StreamSentenceChunker()
    text = "今天天气真不错，我们下午一起去公园散步吧！顺便买杯热奶茶喝。"
    emitted: list[str] = []
    for ch in text:
        emitted.extend(chunker.push(ch))
    emitted.extend(chunker.flush())

    assert len(emitted) >= 3
    assert 6 <= len(emitted[0]) <= 18
    assert emitted[0] == "今天天气真不错，"
    for seg in emitted[1:]:
        assert len(seg) <= 28

    # 校验气泡分隔符 || 与动作标签 [...] 剥离
    chunks = split_speech_chunks("好呀[摇尾巴]||今天一切顺利，咱们继续推进下一步计划吧！")
    assert chunks[0] == "好呀"
    assert all("[" not in c and "]" not in c and "||" not in c for c in chunks)


def test_dual_thread_pipeline_overlaps_synthesis_and_playback(tmp_path):
    vp = VoicePlayer(tmp_path, muted=False)
    wav_raw = _make_wav(0.15)
    synth_times: list[tuple[str, float]] = []
    play_starts: list[tuple[int, float]] = []

    def _fake_synth(text: str) -> bytes:
        time.sleep(0.06)  # 模拟 60ms 后台合成
        synth_times.append((text, time.perf_counter()))
        return wav_raw

    def _fake_play(data: bytes, cancel_ev: threading.Event) -> bool:
        play_starts.append((len(play_starts), time.perf_counter()))
        cancel_ev.wait(timeout=0.14)  # 模拟 140ms 播放
        return not cancel_ev.is_set()

    sess = vp.start_stream_session(synthesize_fn=_fake_synth, play_fn=_fake_play)
    for sent in ("今天天气真不错，", "我们去公园散步吧！", "顺便买杯热奶茶喝。"):
        sess.push_chunk(sent)
    sess.finish()
    assert sess.wait(timeout=5.0) is True

    st = sess.stats()
    assert st["played_chunks"] == 3
    assert st["ttfa_ms"] is not None
    # 因为播放第 1 块（140ms）期间第 2 块（60ms）早已合成待命，块间停顿应极小（< 50ms）
    assert len(st["inter_chunk_gaps_ms"]) == 2
    assert all(gap < 50.0 for gap in st["inter_chunk_gaps_ms"]), f"块间停顿过大：{st['inter_chunk_gaps_ms']}"


def test_barge_in_immediately_aborts_playback_and_clears_queue(tmp_path):
    vp = VoicePlayer(tmp_path, muted=False)
    wav_raw = _make_wav(0.3)
    played: list[int] = []
    started_first = threading.Event()

    def _fake_synth(text: str) -> bytes:
        time.sleep(0.02)
        return wav_raw

    def _fake_play(data: bytes, cancel_ev: threading.Event) -> bool:
        idx = len(played)
        played.append(idx)
        started_first.set()
        # 等待直到被打断或满 1 秒
        interrupted = cancel_ev.wait(timeout=1.0)
        return not interrupted

    sess = vp.start_stream_session(synthesize_fn=_fake_synth, play_fn=_fake_play)
    for idx in range(5):
        sess.push_chunk(f"这是第{idx + 1}段较长的播报内容，用来测试打断。")
    sess.finish()
    assert started_first.wait(timeout=2.0)

    t0 = time.perf_counter()
    res = vp.stop_speaking()
    barge_ms = (time.perf_counter() - t0) * 1000.0
    assert res["ok"] is True and res["interrupted"] is True
    assert barge_ms < 200.0
    assert sess.wait(timeout=2.0) is True
    assert len(played) <= 1, f"打断后不应继续播放后续旧块：played={played}"


def test_voice_nfe_step_setting_and_payload(monkeypatch, tmp_path):
    bridge = PetBridge(tmp_path)
    assert bridge.voice.nfe_step == DEFAULT_NFE_STEP == 12
    assert bridge.voice.speed == DEFAULT_SPEED == 1.15

    r16 = bridge.set_voice_nfe_step(16)
    assert r16["ok"] is True and r16["nfe_step"] == 16
    assert bridge.voice.nfe_step == 16

    # 持久化校验
    saved_cfg = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved_cfg["voice"]["nfe_step"] == 16

    # 切回极速 12 步并检查发往 F5 的 JSON 载荷包含 nfe_step & speed
    bridge.set_voice_nfe_step(12)
    monkeypatch.setenv("VOICE_TTS_URL", "http://127.0.0.1:9880/v1/audio/speech")
    captured: dict = {}

    class _Resp:
        def __init__(self, b: bytes) -> None:
            self._b = b

        def read(self) -> bytes:
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    def _fake_open(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp(_make_wav(0.1))

    monkeypatch.setattr("urllib.request.urlopen", _fake_open)
    raw = bridge.voice.synthesize_local_f5("你好呀小狗")
    assert raw is not None
    assert captured["body"]["nfe_step"] == 12
    assert captured["body"]["speed"] == 1.15


def test_daily_chat_acceleration_vs_tool_query_preservation(tmp_path):
    assert is_tool_or_query_request("今天开心吗") is False
    assert is_tool_or_query_request("晚上吃啥呀") is False
    assert is_tool_or_query_request("帮我查一下桌面的文件列表") is True
    assert is_tool_or_query_request("/日报") is True
    assert is_tool_or_query_request("详细分析一下这个报错的原因和步骤") is True

    engine = ChatEngine(tmp_path)
    captured_reqs: list[dict] = []

    def _fake_tier(tname, messages, timeout):
        captured_reqs.append(dict(engine.router.last_request or {}))
        def _gen():
            yield "今天超开心呀，"
            yield "咱们一起出去晒晒太阳吧！"
        return _gen()

    deltas: list[str] = []
    r_casual = engine.send("今天开心吗", form="slugger", tier_call_fn=_fake_tier, on_delta=deltas.append)
    assert r_casual["ok"] is True
    assert r_casual["casual_chat"] is True
    assert len(deltas) == 2
    assert captured_reqs[-1]["max_tokens"] == CASUAL_CHAT_MAX_TOKENS
    assert "日常闲聊" in captured_reqs[-1]["user"]
    assert captured_reqs[-1]["system"] == ""

    r_query = engine.send("帮我详细分析一下这段代码报错的步骤", form="academy", tier_call_fn=_fake_tier)
    assert r_query["ok"] is True
    assert r_query["casual_chat"] is False
    assert captured_reqs[-1]["max_tokens"] >= 160
    assert "日常闲聊" not in captured_reqs[-1]["user"]

    # safety.py 冻结哈希零改动校验
    assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA
