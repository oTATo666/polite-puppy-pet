# -*- coding: utf-8 -*-
"""批次 R · R2.1 实时对话回合状态机（纯逻辑、无 I/O、零系统嗓子、零动作确认）。

硬规则：
  - RT1：任何路径绝不产出系统 SAPI 朗读动作，故障只走 play_error（预录短句 + 文字气泡）。
  - RT2：语音输入只走 start_llm 作为普通聊天输入，绝不调用任何 Agent 确认或放行动作。
  - RT4：监听即产出 mic_indicator_on，空闲超时自动 mic_off。
"""
from __future__ import annotations

import json
from typing import Any

RT_CONST_JSON = """{
  "hangover_ms": 500,
  "min_speech_ms": 250,
  "max_utterance_s": 20,
  "think_after_ms": 1500,
  "idle_close_s": 45,
  "barge_min_ms": 300,
  "half_duplex": true,
  "ring_buffer_s": 30
}"""

RT_CONST: dict[str, Any] = json.loads(RT_CONST_JSON)

STATES = ("idle", "listening", "hearing", "endpoint", "thinking", "speaking")


def new_ctx(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(RT_CONST)
    if isinstance(overrides, dict):
        cfg.update(overrides)
    return {
        "cfg": cfg,
        "speech_start_ms": 0,
        "speech_end_ms": 0,
        "thinking_start_ms": 0,
        "think_played": False,
        "last_activity_ms": 0,
        "llm_done": False,
    }


def pick_clip(lines_map: dict[str, list[str]], group: str, history: list[str] | None = None) -> str:
    """R1.2 预录短句选择：同组不连续重复，最近 2 条不再选；单条组允许重复；未知组返回空。"""
    if not isinstance(lines_map, dict):
        return ""
    items = [str(x) for x in (lines_map.get(group) or []) if str(x).strip()]
    if not items:
        return ""
    if len(items) == 1:
        chosen = items[0]
        if history is not None:
            history.append(chosen)
        return chosen
    recent = list(history[-2:]) if history else []
    candidates = [x for x in items if x not in recent]
    if not candidates:
        last = history[-1] if history else ""
        candidates = [x for x in items if x != last] or items
    chosen = candidates[0]
    if history is not None:
        history.append(chosen)
    return chosen


def step(
    state: str,
    event: str,
    ctx: dict[str, Any],
    now_ms: int,
    payload: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """纯函数状态转移：step(state, event, ctx, now_ms, payload) -> (new_state, actions)。"""
    p = payload if isinstance(payload, dict) else {}
    cfg = ctx.get("cfg") or RT_CONST
    hangover_ms = int(cfg.get("hangover_ms", RT_CONST["hangover_ms"]))
    min_speech_ms = int(cfg.get("min_speech_ms", RT_CONST["min_speech_ms"]))
    think_after_ms = int(cfg.get("think_after_ms", RT_CONST["think_after_ms"]))
    idle_close_ms = int(cfg.get("idle_close_s", RT_CONST["idle_close_s"])) * 1000
    barge_min_ms = int(cfg.get("barge_min_ms", RT_CONST["barge_min_ms"]))
    half_duplex = bool(cfg.get("half_duplex", RT_CONST["half_duplex"]))
    actions: list[dict[str, Any]] = []

    if event == "error":
        kind = str(p.get("kind") or "unknown")
        actions.append({"type": "play_error", "kind": kind})
        if kind in ("no_mic", "mic_denied"):
            actions.append({"type": "mic_off"})
            return "idle", actions
        return ("listening" if state != "idle" else "idle"), actions

    if event == "mic_off":
        actions.extend([{"type": "purge_audio"}, {"type": "cancel_llm"}, {"type": "cancel_tts"}, {"type": "mic_off"}])
        return "idle", actions

    if event == "mic_on" and state == "idle":
        ctx["last_activity_ms"] = now_ms
        actions.append({"type": "mic_indicator_on"})
        return "listening", actions

    if event == "hotkey_stop" and state in ("speaking", "thinking"):
        ctx["last_activity_ms"] = now_ms
        actions.extend([{"type": "purge_audio"}, {"type": "cancel_llm"}, {"type": "cancel_tts"}])
        return "listening", actions

    if state == "listening":
        if event == "vad_start":
            ctx["speech_start_ms"] = now_ms
            ctx["speech_end_ms"] = 0
            ctx["last_activity_ms"] = now_ms
            return "hearing", actions
        if event in ("tick", "idle_timeout"):
            last = int(ctx.get("last_activity_ms") or 0)
            if event == "idle_timeout" or (last > 0 and now_ms - last >= idle_close_ms):
                actions.extend([{"type": "play_idle"}, {"type": "mic_off"}])
                return "idle", actions
        return "listening", actions

    if state == "hearing":
        if event == "vad_end":
            speech_ms = int(p.get("speech_ms", max(0, now_ms - int(ctx.get("speech_start_ms") or now_ms))))
            silence_ms = int(p.get("silence_ms", hangover_ms))
            if speech_ms < min_speech_ms:
                ctx["last_activity_ms"] = now_ms
                return "listening", actions
            if silence_ms < hangover_ms:
                return "hearing", actions
            ctx["speech_end_ms"] = now_ms
            ctx["last_activity_ms"] = now_ms
            actions.extend([{"type": "play_ack"}, {"type": "finalize_asr"}])
            return "endpoint", actions
        return "hearing", actions

    if state == "endpoint":
        if event == "asr_final":
            ok = bool(p.get("ok"))
            chars = int(p.get("chars") or 0)
            ctx["last_activity_ms"] = now_ms
            if ok and chars > 0:
                ctx["thinking_start_ms"] = now_ms
                ctx["think_played"] = False
                ctx["llm_done"] = False
                # RT2：永远只启动普通聊天 LLM，绝不附带任何动作确认标志
                actions.append({"type": "start_llm", "chars": chars, "voice_origin": True})
                return "thinking", actions
            actions.append({"type": "play_clarify"})
            return "listening", actions
        return "endpoint", actions

    if state == "thinking":
        if event == "llm_first_sentence":
            ctx["last_activity_ms"] = now_ms
            actions.append({"type": "start_tts"})
            return "speaking", actions
        if event == "tick":
            started = int(ctx.get("thinking_start_ms") or now_ms)
            if not ctx.get("think_played") and (now_ms - started >= think_after_ms):
                ctx["think_played"] = True
                actions.append({"type": "play_think"})
        return "thinking", actions

    if state == "speaking":
        if event == "llm_done":
            ctx["llm_done"] = True
            return "speaking", actions
        if event == "playback_end":
            if ctx.get("llm_done") or bool(p.get("llm_done", True)):
                ctx["last_activity_ms"] = now_ms
                return "listening", actions
            return "speaking", actions
        if event == "barge_in":
            # 半双工默认忽略回声/打断；仅耳机模式且语音 >= barge_min_ms 允许打断
            if half_duplex:
                return "speaking", actions
            dur_ms = int(p.get("speech_ms") or 0)
            if dur_ms < barge_min_ms:
                return "speaking", actions
            ctx["speech_start_ms"] = now_ms
            ctx["last_activity_ms"] = now_ms
            actions.extend([
                {"type": "purge_audio"},
                {"type": "cancel_llm"},
                {"type": "cancel_tts"},
                {"type": "play_barge"},
            ])
            return "hearing", actions
        return "speaking", actions

    return state, actions
