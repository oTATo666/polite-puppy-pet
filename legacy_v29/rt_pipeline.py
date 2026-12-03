# -*- coding: utf-8 -*-
"""批次 R · R3 流式对话接声音管线（句子切分 + 口语化后处理 + 语音模式补丁 + 打断/降级）。

硬规则：
  - RT1：绝不调用任何 Windows SAPI / 系统朗读；克隆服务挂了只显示文字气泡 + 播预录 error 短句。
  - RT2：语音输入永远只当作普通聊天输入，绝不触碰 Agent 确认/放行接口。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Iterable, Iterator

import realtime_dialog as RD

# R3.3 语音模式系统提示词补丁（仅在语音会话里附加到 system，不改 persona.json）
VOICE_SYSTEM_PATCH = (
    "【语音对话·自然交流】你现在正和对方用声音聊天，像熟人平时面对面那样自然接话："
    "口语化、松弛、有来有往，一到两句说完，每句尽量不超过20个字；"
    "不要用“首先、其次、综上所述、需要注意的是”这类书面播报腔，也不用列表、标题、Markdown、表情符号、链接和括号旁白；"
    "不确定就直接短问一句确认；对方说“停”或“别说了”就立刻停，不补话。"
)

_HARD_END = set("。！？!?；;\n")
_SOFT_COMMA = set("，,")
_FIRST_SENT_MIN = 10
_HARD_MAX_CHARS = 24

# 表情/动作标签拦截 [...]
_BRACKET_TAG_RE = re.compile(r"\[[^\[\]\n]{1,24}\]")
# Markdown & URL & 旁白 & Emoji 清理（只作用于送去合成的口语文本，不改气泡）
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]+\)")
_MD_HEAD_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+\.\s+)")
_MD_INLINE_RE = re.compile(r"[`*_~]+")
_STAGE_PAREN_RE = re.compile(r"（[^（）]{1,24}）|\([^()]{1,24}\)")
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+")
_KAOMOJI_RE = re.compile(r"(?:QAQ|QwQ|TvT|Orz|>_<|\^_\^|o_o|T_T)", re.I)
_STIFF_SPEECH_RE = re.compile(r"(?:^|[。！？!?\s])(?:首先|其次|最后|此外|另外|综上所述|总而言之|需要注意的是|总结如下)[，,：:]?")


def spoken_text(text: str) -> str:
    """R3.2 口语化后处理（只作用于送去合成的文本，不改聊天气泡）。"""
    s = str(text or "")
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _BRACKET_TAG_RE.sub("", s)
    s = _URL_RE.sub("链接", s)
    s = _MD_HEAD_RE.sub("", s)
    s = _MD_INLINE_RE.sub("", s)
    s = _STAGE_PAREN_RE.sub("", s)
    s = _EMOJI_RE.sub("", s)
    s = _KAOMOJI_RE.sub("", s)
    s = _STIFF_SPEECH_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def stream_sentences(token_iter: Iterable[str]) -> Iterator[str]:
    """R3.1 流式句子切分器：
    - 遇 。！？!?；\\n 立即出句；
    - 缓冲 >= 24 字强制出句；
    - 首句缓冲 >= 10 字且遇 ，, 即可提前出；
    - 拦截 [...] 标签不进入朗读文本。
    """
    buf = ""
    emitted_first = False
    in_tag = False

    def _flush(force_txt: str) -> str:
        cleaned = spoken_text(force_txt)
        return cleaned

    for tok in token_iter:
        if not tok:
            continue
        for ch in str(tok):
            if ch == "[":
                in_tag = True
                continue
            if in_tag:
                if ch == "]":
                    in_tag = False
                continue
            buf += ch
            plain_len = len(buf.strip())
            if ch in _HARD_END:
                out = _flush(buf)
                buf = ""
                if out:
                    emitted_first = True
                    yield out
            elif (not emitted_first) and (ch in _SOFT_COMMA) and plain_len >= _FIRST_SENT_MIN:
                out = _flush(buf)
                buf = ""
                if out:
                    emitted_first = True
                    yield out
            elif plain_len >= _HARD_MAX_CHARS:
                out = _flush(buf)
                buf = ""
                if out:
                    emitted_first = True
                    yield out

    if buf.strip():
        out = _flush(buf)
        if out:
            yield out


class RealtimeVoicePipeline:
    """R3 实时语音对话编排器（连接状态机、流式 LLM、克隆 TTS 与打断/降级）。"""

    def __init__(
        self,
        play_clip_fn: Callable[[str], None],
        speak_clone_fn: Callable[[str, int], bool],
        purge_audio_fn: Callable[[], None],
        cfg_overrides: dict[str, Any] | None = None,
    ):
        self.play_clip_fn = play_clip_fn
        self.speak_clone_fn = speak_clone_fn
        self.purge_audio_fn = purge_audio_fn
        self.ctx = RD.new_ctx(cfg_overrides)
        self.state = "idle"
        self.gen = 0
        self.cancelled = False
        self.diag: dict[str, Any] = {
            "state": "idle",
            "asr_engine": "legacy",
            "mode": "half" if self.ctx["cfg"].get("half_duplex", True) else "headphone",
            "last_endpoint_ms": 0,
            "last_ack_ms": 0,
            "last_first_sound_ms": 0,
            "last_barge_ms": 0,
            "asr_rtf": 0.0,
            "mic": "off",
        }

    def _sync_diag(self) -> None:
        self.diag["state"] = self.state
        self.diag["mic"] = "off" if self.state == "idle" else "on"
        self.diag["mode"] = "half" if self.ctx["cfg"].get("half_duplex", True) else "headphone"

    def dispatch(self, event: str, now_ms: int | None = None, payload: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        t = int(now_ms if now_ms is not None else time.monotonic() * 1000)
        self.state, actions = RD.step(self.state, event, self.ctx, t, payload)
        self._sync_diag()
        for act in actions:
            atype = act.get("type")
            if atype == "play_ack":
                self.play_clip_fn("ack")
                self.diag["last_ack_ms"] = max(1, int(time.monotonic() * 1000) - t)
            elif atype == "play_think":
                self.play_clip_fn("think")
            elif atype == "play_clarify":
                self.play_clip_fn("clarify")
            elif atype == "play_barge":
                self.play_clip_fn("barge")
            elif atype == "play_error":
                self.play_clip_fn("error")
            elif atype == "play_idle":
                self.play_clip_fn("idle")
            elif atype == "purge_audio":
                self.gen += 1
                self.cancelled = True
                self.purge_audio_fn()
        return actions

    def run_stream_turn(self, token_iter: Iterable[str], endpoint_ts_ms: int | None = None) -> dict[str, Any]:
        """消费 LLM 流式 token：边出句边送克隆合成；中途打断则旧 gen 作废；克隆挂了走 RT1 降级。"""
        ep_ms = int(endpoint_ts_ms if endpoint_ts_ms is not None else time.monotonic() * 1000)
        self.cancelled = False
        self.gen += 1
        my_gen = self.gen
        spoken_chunks: list[str] = []
        clone_failed = False

        for sent in stream_sentences(token_iter):
            if self.cancelled or my_gen != self.gen:
                break
            if self.state == "thinking":
                self.dispatch("llm_first_sentence")
            ok = False
            try:
                ok = bool(self.speak_clone_fn(sent, my_gen))
            except Exception:
                ok = False
            if not ok:
                clone_failed = True
                # RT1：克隆服务不可用 → 只播预录 error 短句，绝不调用系统嗓子
                self.play_clip_fn("error")
                break
            if not spoken_chunks:
                self.diag["last_first_sound_ms"] = max(1, int(time.monotonic() * 1000) - ep_ms)
            spoken_chunks.append(sent)

        if not self.cancelled and my_gen == self.gen:
            self.dispatch("llm_done")
            self.dispatch("playback_end", payload={"llm_done": True})

        return {
            "ok": not clone_failed,
            "cancelled": self.cancelled or my_gen != self.gen,
            "spoken_count": len(spoken_chunks),
            "clone_degraded": clone_failed,
        }

    def barge_in(self, speech_ms: int = 350) -> list[dict[str, Any]]:
        t0 = time.perf_counter()
        acts = self.dispatch("barge_in", payload={"speech_ms": speech_ms})
        if any(a.get("type") == "purge_audio" for a in acts):
            self.diag["last_barge_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return acts
