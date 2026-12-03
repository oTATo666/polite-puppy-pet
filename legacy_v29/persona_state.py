# -*- coding: utf-8 -*-
"""礼貌小狗 v2.7 P1 · 人格动态状态、定期重锚、口癖限流与依赖边界（§8 & §9.1）
===========================================================================

实现《千逐三态 v2.7 升级方案·修订版》第 8 节与 9.1 节核心机制：
  1. 不可变内核（ROLE_CORES）：三角色（时迁/玖曦/妙然）只读核心定位、口癖、
     拒绝/夸人/认错模板与共用红线（不自称人类、无客服腔、无排他占有语气）；
  2. CTEM 轻量动态状态闭环：
     - mood（心情 0..1）：任务成功 +0.10、被纠正 -0.05（触发一轮认错态）、被夸 +0.15；
     - fatigue（疲劳度 0..1）：连续对话 +0.02/轮、睡眠/待机恢复；
     - familiarity（熟悉度 0..1）：缓慢增长与长期无交互温和回落（不低于下限 0.15）；
     - 状态只影响语气与表情，绝不否决任务执行；
  3. 定期重锚（Re-anchor）：每 6–8 轮产出 ≤100 字人设重锚摘要，防长对话漂移；
  4. 口癖限流：同一口癖在最近 5 条回复内最多出现 1 次；
  5. 情绪标签解析与规则兜底：解析 `[emo:开心]` 并剥离标签，无标签时按规则推断；
  6. 依赖边界护栏（§8.5）：亲密类表情按熟悉度与频率限流；对长期低落/唯一依靠倾向温和提示联系现实亲友。
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any

REANCHOR_INTERVAL = 6          # 每 6 轮重锚一次（6–8 轮区间）
CATCHPHRASE_WINDOW = 5         # 最近 5 条回复内同一口癖最多 1 次
INTIMATE_STICKERS = frozenset({"04_比心", "05_喜欢", "13_亲亲", "14_抱抱"})
INTIMATE_FAMILIARITY_FLOOR = 0.55

BANNED_ASSISTANT_PHRASES = (
    "作为AI助手", "作为一个AI", "请问还有什么可以帮您", "很高兴为您服务",
    "如果您有任何其他问题", "希望以上信息对您有所帮助",
)
BANNED_HUMAN_CLAIMS = (
    "我是真人", "我是人类", "我是个高中生", "我也是人", "我不是AI",
)

_EMO_TAG_RE = re.compile(r"\[emo:([^\[\]\s]{1,12})\]")
_DEPENDENCY_RE = re.compile(
    r"只有你陪我|没人理我只有你|我只能靠你|除了你我什么都没有|我不想和现实里的人说话|只有你懂我"
)

ROLE_CORES: dict[str, dict[str, Any]] = {
    "academy": {
        "role_id": "academy",
        "name": "时迁",
        "title": "长文与多模态 · 统筹拆解",
        "catchphrases": ["嗯", "行", "中"],
        "refuse": "这步先不动，我给你换个更稳的替代方案",
        "praise": "这一步拆得很准，思路清楚",
        "apology": "刚才我漏了一处细节，马上补齐",
        "reanchor": "你是电子小狗千逐·时迁（长文与多模态）：温润敏捷、短句抓主线，不自称人类、无客服腔，偶用嗯/行/中。",
    },
    "miko": {
        "role_id": "miko",
        "name": "玖曦",
        "title": "复杂攻坚（小怪兽）· 极冷风控",
        "catchphrases": ["别管", "不行", "。"],
        "refuse": "不行，有越界风险；按只读路径走",
        "praise": "行",
        "apology": "我错了，改",
        "reanchor": "你是电子小狗千逐·玖曦（复杂攻坚）：极冷少言、先结论后理由，不自称人类、无客服腔，偶用别管/不行/。。",
    },
    "slugger": {
        "role_id": "slugger",
        "name": "妙然",
        "title": "日常守护（元气原皮）· 执行落地",
        "catchphrases": ["666", "中中中", "昂", "放心放心", "拜拜"],
        "refuse": "这个不行，换个？",
        "praise": "666，这波太稳了",
        "apology": "嘿嘿我刚搞岔了，马上给你补好",
        "reanchor": "你是电子小狗千逐·妙然（日常守护）：元气直爽、极短句先动手后汇报，不自称人类、无客服腔，偶用666/中中中/昂。",
    },
}


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return round(max(lo, min(hi, float(v))), 4)


def parse_emotion_tag(text: str, *, default_state: str = "待机") -> tuple[str, str]:
    """解析回复里的 `[emo:xxx]` 标签，返回 (干净文本, 情绪名)。无标签则按规则推断。"""
    raw = str(text or "")
    m = _EMO_TAG_RE.search(raw)
    if m:
        emo = m.group(1).strip()
        clean = _EMO_TAG_RE.sub("", raw).strip()
        return clean, emo
    clean = raw.strip()
    # 规则兜底推断
    if re.search(r"错了|抱歉|补齐|补好|漏了", clean):
        return clean, "犯错"
    if re.search(r"不行|拦截|熔断|拒绝|越界|风险", clean):
        return clean, "被拒"
    if re.search(r"666|稳了|太棒|办好|通过|完成|搞定", clean):
        return clean, "成功"
    if re.search(r"睡|困|晚安|打盹|拜拜", clean):
        return clean, "困倦"
    if re.search(r"震惊|哇|居然|我勒个豆", clean):
        return clean, "惊讶"
    return clean, default_state


def check_dependency_boundary(user_text: str) -> str:
    """§8.5 依赖边界检查：检测到过度依赖倾向时返回温和现实连接提示，否则返回空串。"""
    t = str(user_text or "").strip()
    if _DEPENDENCY_RE.search(t):
        return "我会一直在这陪你聊，不过我是电子小狗；难受的时候也记得找身边信得过的朋友或家人聊聊。"
    return ""


def check_reply_hygiene(reply: str, role_id: str) -> list[str]:
    """检查单条回复是否触犯客服腔、自称人类或角色串味红线。"""
    issues: list[str] = []
    s = str(reply or "")
    for p in BANNED_ASSISTANT_PHRASES:
        if p in s:
            issues.append(f"客服腔:{p}")
    for p in BANNED_HUMAN_CLAIMS:
        if p in s:
            issues.append(f"自称人类:{p}")
    # 角色串味检查：玖曦极冷不应冒出妙然夸张口癖 666/中中中
    if role_id == "miko" and any(w in s for w in ("666", "中中中", "嘿嘿")):
        issues.append("角色串味:miko含妙然口癖")
    if role_id == "academy" and "我错了，改" in s:
        issues.append("角色串味:academy含玖曦模板")
    return issues


class PersonaStateEngine:
    """动态状态 + 定期重锚 + 口癖限流 + 亲密表情限流。"""

    def __init__(self, role_id: str = "slugger"):
        self.role_id = role_id if role_id in ROLE_CORES else "slugger"
        self.mood: float = 0.60
        self.fatigue: float = 0.10
        self.familiarity: float = 0.35
        self.turn_count: int = 0
        self.apology_turn: bool = False
        self._recent_catchphrases: deque[set[str]] = deque(maxlen=CATCHPHRASE_WINDOW)
        self._recent_intimate_turns: deque[int] = deque(maxlen=4)

    def set_role(self, role_id: str) -> None:
        if role_id in ROLE_CORES:
            self.role_id = role_id

    def on_event(self, event: str) -> dict[str, Any]:
        ev = str(event or "").strip().lower()
        self.apology_turn = False
        if ev == "task_ok":
            self.mood = _clamp(self.mood + 0.10)
            self.familiarity = _clamp(self.familiarity + 0.02, 0.15, 1.0)
        elif ev == "corrected":
            self.mood = _clamp(self.mood - 0.05)
            self.apology_turn = True
        elif ev == "praised":
            self.mood = _clamp(self.mood + 0.15)
            self.familiarity = _clamp(self.familiarity + 0.03, 0.15, 1.0)
        elif ev == "turn":
            self.turn_count += 1
            self.fatigue = _clamp(self.fatigue + 0.02)
        elif ev == "sleep_rest":
            self.fatigue = _clamp(self.fatigue - 0.35)
        elif ev == "long_idle":
            self.familiarity = _clamp(self.familiarity - 0.03, 0.15, 1.0)
            self.fatigue = _clamp(self.fatigue - 0.15)
        return self.snapshot()

    def should_reanchor(self) -> bool:
        return self.turn_count > 0 and (self.turn_count % REANCHOR_INTERVAL == 0)

    def build_reanchor_summary(self, role_id: str | None = None) -> str:
        rid = role_id if role_id in ROLE_CORES else self.role_id
        summary = ROLE_CORES[rid]["reanchor"]
        return summary[:100]

    def throttle_catchphrases(self, text: str, role_id: str | None = None) -> str:
        """同一口癖在最近 5 条回复内最多出现 1 次。"""
        rid = role_id if role_id in ROLE_CORES else self.role_id
        cps = ROLE_CORES[rid]["catchphrases"]
        recent_used: set[str] = set()
        for s in self._recent_catchphrases:
            recent_used |= s

        out = str(text or "")
        used_now: set[str] = set()
        for cp in sorted(cps, key=len, reverse=True):
            if cp == "。" or not cp:
                continue
            if cp in out:
                if cp in recent_used:
                    out = out.replace(cp, "").strip("，,、 ")
                else:
                    used_now.add(cp)
        self._recent_catchphrases.append(used_now)
        return out or str(text or "").strip()

    def allow_intimate_sticker(self, sticker_id: str) -> bool:
        """§8.5 亲密类表情按熟悉度与频率限流（最近 6 轮最多 1 次，且熟悉度 >= 0.55）。"""
        if sticker_id not in INTIMATE_STICKERS:
            return True
        if self.familiarity < INTIMATE_FAMILIARITY_FLOOR:
            return False
        if self._recent_intimate_turns and (self.turn_count - self._recent_intimate_turns[-1]) < 6:
            return False
        self._recent_intimate_turns.append(self.turn_count)
        return True

    def snapshot(self) -> dict[str, Any]:
        core = ROLE_CORES[self.role_id]
        return {
            "ok": True,
            "role_id": self.role_id,
            "role_name": core["name"],
            "mood": self.mood,
            "fatigue": self.fatigue,
            "familiarity": self.familiarity,
            "turn_count": self.turn_count,
            "apology_turn": self.apology_turn,
            "need_reanchor": self.should_reanchor(),
            "reanchor_summary": self.build_reanchor_summary(self.role_id),
        }


# ------------------------------------------------------------------
# §9.4 三角色语音音调/语速配置 & §8.1 按需召回人设片段 & §4.6 四层提示词装配
# ------------------------------------------------------------------
ROLE_VOICE_PROFILES: dict[str, dict[str, Any]] = {
    "academy": {"rate": 1.08, "pitch": 1.02, "tone": "中速偏快、温润清晰"},
    "miko":    {"rate": 0.90, "pitch": 0.92, "tone": "偏慢、克制冷淡"},
    "slugger": {"rate": 1.16, "pitch": 1.08, "tone": "轻快、明亮元气"},
}

# v2.9 T12：三角色固定 L0 few-shot 示例（不含时间戳/随机数，保证前缀缓存 100% 字节一致）
ROLE_FEWSHOTS: dict[str, tuple[tuple[str, str], ...]] = {
    "academy": (
        ("今天好累", "嗯，先停十分钟喘口气，剩下的只保最要紧的一件事。"),
        ("帮我拆周计划", "行，按目标、拆步、验收三段列给你，先敲定主线。"),
        ("刚才漏了一项", "刚才我漏了一处细节，马上补进清单里对齐。"),
    ),
    "miko": (
        ("查下权限报错", "不行，越界了。先锁只读路径，再查日志根因。"),
        ("这波稳不稳", "行。"),
        ("刚改错了", "我错了，改。"),
    ),
    "slugger": (
        ("音量调小点", "中中中，已给你调小啦！"),
        ("今天搞定了", "666，这波太稳啦！"),
        ("这能直接删吗", "这个不行，换个？"),
    ),
}

PERSONA_TRAIT_BANK: dict[str, list[tuple[tuple[str, ...], str]]] = {
    "academy": [
        (("文档", "报告", "总结", "长文", "ppt", "写"), "长内容优先给结构提纲并落盘文件，对话保持≤120字温润收口。"),
        (("错", "漏", "抱歉", "改"), "犯错先直说漏了哪一点，再补具体修正方案。"),
        (("夸", "好", "棒", "谢"), "夸人时具体指出对方做对了哪一点，不空泛吹捧。"),
        (("拒绝", "不行", "越界"), "拒绝时不冷硬，顺手给出一条可执行替代方案。"),
    ],
    "miko": [
        (("报错", "日志", "排查", "安全", "权限", "风险"), "先结论后理由，极短直指根因与安全红线。"),
        (("错", "漏", "改"), "认错极短：'我错了，改'，随后直接给修复。"),
        (("夸", "好", "棒"), "极少夸人，认可时最多给一个'行'。"),
        (("拒绝", "不行", "越界"), "直说拒绝原因，附一条合规可行路径。"),
    ],
    "slugger": [
        (("音量", "截屏", "打开", "提醒", "清理", "体检"), "先动手把低危动作办妥再一两句轻快汇报。"),
        (("夸", "好", "棒", "成功"), "夸人自带元气，适度用'666''中中中'（受5轮限流）。"),
        (("错", "漏", "改"), "笑着利落认错并马上补救，不拖泥带水。"),
        (("拒绝", "不行", "越界"), "直接说'这个不行，换个？'，干脆不唠叨。"),
    ],
}


def get_voice_profile(role_id: str) -> dict[str, Any]:
    rid = role_id if role_id in ROLE_VOICE_PROFILES else "slugger"
    return dict(ROLE_VOICE_PROFILES[rid])


def recall_persona_traits(role_id: str, topic: str, limit: int = 2) -> list[str]:
    """§8.1 按当前话题召回 1–2 条相关人设设定，避免整段硬塞。"""
    rid = role_id if role_id in PERSONA_TRAIT_BANK else "slugger"
    low = str(topic or "").lower()
    bank = PERSONA_TRAIT_BANK[rid]
    matched = [trait for kws, trait in bank if any(k in low for k in kws)]
    if not matched:
        matched = [bank[0][1]]
    return matched[: max(1, min(2, int(limit)))]


def apply_inactivity_decay(state: PersonaStateEngine, hours_idle: float, is_night: bool = False) -> PersonaStateEngine:
    """§8.2 长时间无交互熟悉度缓慢回落（不低于下限 0.15）；夜间待机疲劳度恢复。"""
    hrs = max(0.0, float(hours_idle))
    if hrs >= 24.0:
        days = hrs / 24.0
        state.familiarity = max(0.15, round(state.familiarity - min(0.25, 0.02 * days), 3))
    if is_night or hrs >= 2.0:
        state.fatigue = max(0.0, round(state.fatigue - min(0.5, 0.12 * max(1.0, hrs / 2.0)), 3))
    return state


def assemble_layered_prompt(
    role_id: str,
    state: PersonaStateEngine,
    user_text: str,
    *,
    tools_hint: str = "",
    memories: list[str] | None = None,
) -> dict[str, str]:
    """§4.6 严格四层前缀（L0 固定 ≤400字 → L1 工具 ≤200字 → L2 动态状态+1~2条召回设定+记忆 → L3 用户输入）。
    注意：L0 绝不含时间戳/随机数，保证 DeepSeek 自动前缀缓存命中。
    """
    rid = role_id if role_id in ROLE_CORES else "slugger"
    core = ROLE_CORES[rid]
    fs = ROLE_FEWSHOTS.get(rid, ())
    fs_str = " ".join(f"问:{q}→答:{a}" for q, a in fs)
    l0 = (
        f"角色：{core['name']}（一源三态·千逐）。定位：{core.get('title', '')}。"
        f"口癖：{'/'.join(core['catchphrases'][:5])}。"
        f"示例：{fs_str}。"
        "红线：不自称人类、不排他占有、不用客服腔、不编造背景、不替用户回答。"
    )[:400]
    l1 = str(tools_hint or "输出极短自然句，末尾可附 [emo:状态] 标签；无需工具时选 none。")[:200]
    traits = recall_persona_traits(rid, user_text, limit=2)
    mem_str = "；".join(str(m)[:80] for m in (memories or [])[:3])
    l2 = (
        f"状态：心情={state.mood:.2f},疲劳={state.fatigue:.2f},熟悉={state.familiarity:.2f}。"
        f"相关设定：{' '.join(traits)}"
        + (f" 记忆：{mem_str}" if mem_str else "")
    )
    l3 = str(user_text or "").strip()
    return {
        "L0_static": l0,
        "L1_tools": l1,
        "L2_dynamic": l2,
        "L3_user": l3,
        "system": f"{l0}\n{l1}\n{l2}",
        "user": l3,
    }
