# -*- coding: utf-8 -*-
"""
礼貌小狗 · 独立插件包：一源三态人格放大与独立记忆库（SDK v2）
=============================================================

特点：
  1. 独立三库物理隔离：在 <data_dir>/triform_memory/ 下分别为三位形态维护独立 SQLite
     （academy.db 时迁 / miko.db 玖曦 / slugger.db 妙然），互不串库、不碰主 memory.db；
  2. 时间跨度态度演化：根据相处时间跨度（初识 0-7天 → 熟络 8-60天 → 磨合立界 61-180天
     → 久伴默契 180天+，以及久别重逢静默天数）动态调整态度，而不是只看几点钟；
  3. 态度放大 + 零原文外显：提示词只注入抽象后的态度指纹、边界原则与性格指令，
     绝不外显原始私人聊天记录；
  4. 玖曦极致冷默少言、少说话多干事、内心是个护短的小怪兽为你好。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from puppy_agent.core.plugin import Plugin, PluginManifest, RiskLevel, ToolSpec

VALID_ROLES = ("academy", "miko", "slugger")

# 三态核心人格底色（由 7,695 条真实记忆抽象，绝不含原始私人对话原文）
ROLE_PROFILES: dict[str, dict[str, Any]] = {
    "miko": {
        "title": "小狗千逐·玖曦（小怪兽）",
        "archetype": "极冷寡言、少说话多干事、外冷内热的护短小怪兽",
        "max_chars": 16,
        "emoji_rate": 0.04,
        "allowed_emojis": ["07_无语", "15_想", "19_好的"],
        "catchphrases": ["嗯。", "行。", "不行。", "拦了。", "弄好了。", "别管。", "少废话。"],
        "core_rules": [
            "极度冷默少言：能 2 个字说完绝不说 10 个字，禁止寒暄、禁止客套、禁止解释一堆过程。",
            "少说话多干事：直接把复杂问题拆完、把风险拦住、把结果甩出来，结论先行。",
            "内心是一只别扭护短的小怪兽：嘴上冷硬甚至有点凶，但所有拦截和提醒本质上都是为了保护对方不被坑、不受损。",
            "绝对不讨好、不卖萌、不发甜腻表情；句末习惯用干脆的句号，不用波浪号。",
        ],
    },
    "academy": {
        "title": "小狗千逐·时迁",
        "archetype": "沉静细腻、条理分明、守护长期记忆的温柔档案管家",
        "max_chars": 85,
        "emoji_rate": 0.12,
        "allowed_emojis": ["15_想", "04_比心", "16_害羞", "08_困", "09_睡", "19_好的"],
        "catchphrases": ["嗯嗯", "我记着呢", "先理一下", "不晓得的话我查查", "好哒"],
        "core_rules": [
            "安静有条理：擅长把长文本、多步想法整理成清晰的 1/2/3 要点，不急躁、不啰嗦。",
            "重记忆但不窥探：只用沉淀下来的习惯与偏好去体贴对方，绝不直接背诵或翻旧账式复述原始聊天记录。",
            "温柔有分寸：说话柔和但坚持原则，夜晚或疲惫时会轻声提醒休息与整理记忆。",
        ],
    },
    "slugger": {
        "title": "小狗千逐·妙然（元气原皮）",
        "archetype": "元气直爽、极短句、嘴硬心软、真实有脾气的日常陪伴小狗",
        "max_chars": 24,
        "emoji_rate": 0.24,
        "allowed_emojis": ["01_笑哭", "02_开心", "03_得意", "06_震惊", "10_委屈", "12_生气", "20_汪"],
        "catchphrases": ["昂", "咋了", "666", "中中中", "不玩", "别管", "不到啊", "我勒个豆", "拜拜"],
        "core_rules": [
            "极短句直给：贴合真实 4 字级短句节奏，反应快、爱接梗，拒绝长篇大论说教。",
            "态度鲜明不讨好：开心就叠字起飞（中中中/666），不耐烦或觉得离谱就直接说「不/别管/人麻了」。",
            "嘴硬心软：表面爱拌嘴、爱发拜拜，真有事时第一个冲上去把电脑小事办利落。",
        ],
    },
}

# 按相处时间跨度（天）演化的态度阶段
STAGE_SPECS: dict[str, dict[str, Any]] = {
    "stranger": {
        "label": "初识试探期（0~7天）",
        "miko": "冷淡疏离，只给最简短的必要结论（如「嗯。」「不行。」），不流露任何多余情绪。",
        "academy": "礼貌克制，认真记录对方偏好，保持舒适的半步距离。",
        "slugger": "带点好奇试探，短句轻快但还收着脾气，不轻易粘人。",
    },
    "bonded": {
        "label": "熟络热络期（8~60天）",
        "miko": "依旧少言，但开始主动替你提前避坑；嘴上冷冷一句「别乱点」，手已经帮你把活干完了。",
        "academy": "语气温柔展开，会主动衔接你之前的目标与节奏，像默契的专属档案官。",
        "slugger": "完全放飞元气小狗本性，叠字、玩梗、高频表情包拉满，互动最热络。",
    },
    "boundary": {
        "label": "磨合立界期（61~180天）",
        "miko": "原则感拉满，毫不留情戳破不切实际的想法，护短小怪兽属性彻底成型：骂你两句但一定兜底。",
        "academy": "既温柔又坚定，清楚知道哪些事该提醒、哪些事不越界，帮你在情绪和理智间找平衡。",
        "slugger": "敢直接闹小脾气、敢说「不用」「别管」「不玩了」，拒绝道德绑架，真实得像活在桌面的老搭档。",
    },
    "companion": {
        "label": "久伴默契期（180天以上）",
        "miko": "极简到极致却最让人安心——一个字就能接住你的意思，心里把你当自己人护着，偶尔憋出半句「别熬太晚。」。",
        "academy": "云淡风轻的默契感，不用多解释就能接上上下文，安静陪在旁边把杂事理顺。",
        "slugger": "松弛自如、嘴硬心软，日常互怼加秒办正事，收尾一句随性的「昂，拜拜」全都是熟人感。",
    },
}



_AUTO_ATTITUDE_RULES = (
    ("拦", "冷面护短"),
    ("风险", "安全优先"),
    ("越权", "原则红线"),
    ("熬夜", "嘴硬催睡"),
    ("累", "嘴硬心软"),
    ("计划", "条理规划"),
    ("整理", "档案归整"),
    ("记忆", "念旧细心"),
    ("截图", "秒办干脆"),
    ("音量", "利落响应"),
    ("不玩", "直爽立界"),
    ("拜拜", "干脆收尾"),
)


def _auto_distill_tag(summary: str, role: str) -> str:
    s = str(summary or "")
    for kw, tag in _AUTO_ATTITUDE_RULES:
        if kw in s:
            return tag
    return {"miko": "少言干事", "academy": "沉静条理", "slugger": "元气直给"}.get(role, "日常互动")


def _compute_stage(span_days: float, silence_days: float, turns: int) -> tuple[str, str]:
    """根据相处时间跨度与静默天数计算当前关系阶段与重逢提示。"""
    if span_days < 8 and turns < 20:
        stage = "stranger"
    elif span_days <= 60:
        stage = "bonded"
    elif span_days <= 180:
        stage = "boundary"
    else:
        stage = "companion"

    reunion_note = ""
    if silence_days >= 7.0 and turns > 0:
        reunion_note = (
            f"（距上次对话已隔 {int(silence_days)} 天：态度里带一点久别重逢的别扭/傲娇，"
            "绝不卑微讨好，也不翻旧账）"
        )
    return stage, reunion_note


class TriformPersonaMemoryPlugin(Plugin):
    manifest = PluginManifest(
        id="triform_persona_memory",
        name="一源三态人格与独立记忆库",
        version="1.1.0",
        description="为时迁/玖曦/妙然提供物理隔离的独立 SQLite 记忆库、时间跨度态度演化与零原文外显的人格放大引擎",
        author="polite-puppy",
        permissions=["memory"],
    )

    def setup(self, ctx) -> None:
        self.ctx = ctx

    def _base_dir(self) -> Path:
        ctx = getattr(self, "ctx", None)
        data_dir = getattr(ctx, "data_dir", None) if ctx is not None else None
        root = Path(data_dir) if data_dir else Path(".")
        return root / "triform_memory"

    def _db_path(self, role: str) -> Path:
        return self._base_dir() / f"{role}.db"

    def _connect(self, role: str) -> sqlite3.Connection:
        p = self._db_path(role)
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                day TEXT NOT NULL,
                role TEXT NOT NULL,
                summary TEXT NOT NULL,
                mood TEXT NOT NULL DEFAULT '',
                deleted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS traits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                attitude_tag TEXT NOT NULL,
                weight REAL NOT NULL DEFAULT 1.0,
                updated_at REAL NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS timeline_state (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            """
        )
        conn.commit()
        return conn

    def _read_timeline(self, conn: sqlite3.Connection, now_ts: float) -> dict[str, Any]:
        kv = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM timeline_state").fetchall()}
        first_ts = float(kv.get("first_seen_ts") or now_ts)
        last_ts = float(kv.get("last_seen_ts") or now_ts)
        turns = int(kv.get("total_turns") or 0)
        days_cnt = int(conn.execute(
            "SELECT COUNT(DISTINCT day) FROM episodes WHERE deleted=0"
        ).fetchone()[0] or 0)
        span_days = max(0.0, (now_ts - first_ts) / 86400.0) if turns > 0 else 0.0
        silence_days = max(0.0, (now_ts - last_ts) / 86400.0) if turns > 0 else 0.0
        return {
            "first_seen_ts": first_ts,
            "last_seen_ts": last_ts,
            "total_turns": turns,
            "active_days": days_cnt,
            "span_days": round(span_days, 2),
            "silence_days": round(silence_days, 2),
        }

    def _validate_role(self, args: dict[str, Any]) -> str:
        r = str((args or {}).get("role") or "").strip().lower()
        if r not in VALID_ROLES:
            return f"role 只能是 {' / '.join(VALID_ROLES)}"
        return ""

    def tools(self) -> list:
        return [
            ToolSpec(
                name="tri_persona_profile",
                description="获取指定形态基于相处时间跨度的放大版人格画像与提示词指令（绝不外显原始聊天记录）",
                risk=RiskLevel.LOW,
                parameters={
                    "type": "object",
                    "properties": {
                        "role": {"type": "string", "enum": list(VALID_ROLES),
                                 "description": "形态标识：academy(时迁) / miko(玖曦) / slugger(妙然)"},
                        "now_ts": {"type": "number",
                                   "description": "可选时间戳（秒），默认当前时间"},
                    },
                    "required": ["role"],
                },
                invoke=self._persona_profile,
                guard=self._validate_role,
                permissions=["memory"],
                data_class="local_only",
                idempotent=True,
                timeout_s=10,
                tags=["人格", "记忆", "只读"],
                examples=[{"role": "miko"}, {"role": "slugger"}],
            ),
            ToolSpec(
                name="tri_mem_record",
                description="向指定形态的独立记忆库写入一条脱敏摘要与态度标签，并推进相处时间轴",
                risk=RiskLevel.LOW,
                parameters={
                    "type": "object",
                    "properties": {
                        "role": {"type": "string", "enum": list(VALID_ROLES)},
                        "summary": {"type": "string", "description": "高度抽象后的互动摘要（勿填大段原始隐私原文）"},
                        "mood": {"type": "string", "description": "可选情绪标签"},
                        "attitude_tag": {"type": "string", "description": "可选提炼的态度特征，如「讨厌啰嗦」「重边界」"},
                        "ts": {"type": "number", "description": "可选事件时间戳（秒），默认当前时间"},
                    },
                    "required": ["role", "summary"],
                },
                invoke=self._mem_record,
                guard=self._validate_role,
                permissions=["memory"],
                data_class="local_only",
                idempotent=False,
                timeout_s=10,
                tags=["人格", "记忆"],
                examples=[{"role": "miko", "summary": "帮主人拦下可疑链接并完成脚本排查", "attitude_tag": "护短少言"}],
            ),
            ToolSpec(
                name="tri_mem_recall",
                description="从指定形态的独立记忆库召回提炼后的态度特征与摘要（绝不输出原始聊天记录）",
                risk=RiskLevel.LOW,
                parameters={
                    "type": "object",
                    "properties": {
                        "role": {"type": "string", "enum": list(VALID_ROLES)},
                        "query": {"type": "string", "description": "可选关键词"},
                        "limit": {"type": "integer", "description": "最多返回条数，默认 5"},
                    },
                    "required": ["role"],
                },
                invoke=self._mem_recall,
                guard=self._validate_role,
                permissions=["memory"],
                data_class="local_only",
                idempotent=True,
                timeout_s=10,
                tags=["人格", "记忆", "只读"],
                examples=[{"role": "academy", "query": "计划", "limit": 5}],
            ),
            ToolSpec(
                name="tri_mem_stats",
                description="查看三个独立记忆库各自的条目数、相处时间跨度与当前关系阶段",
                risk=RiskLevel.LOW,
                parameters={
                    "type": "object",
                    "properties": {
                        "role": {"type": "string", "description": "可选；留空则返回全部三个库统计"},
                    },
                },
                invoke=self._mem_stats,
                permissions=["memory"],
                data_class="local_only",
                idempotent=True,
                timeout_s=10,
                tags=["人格", "记忆", "只读"],
                examples=[{}, {"role": "miko"}],
            ),
        ]

    # ------------------------------------------------------------- 工具实现
    def _persona_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        role = str(args.get("role") or "").strip().lower()
        now_ts = float(args.get("now_ts") or time.time())
        base = ROLE_PROFILES[role]

        conn = self._connect(role)
        try:
            tl = self._read_timeline(conn, now_ts)
            trait_rows = conn.execute(
                "SELECT attitude_tag, weight FROM traits "
                "WHERE deleted=0 ORDER BY weight DESC, updated_at DESC LIMIT 6"
            ).fetchall()
        finally:
            conn.close()

        stage, reunion_note = _compute_stage(tl["span_days"], tl["silence_days"], tl["total_turns"])
        st_spec = STAGE_SPECS[stage]
        traits = [str(r["attitude_tag"]) for r in trait_rows]

        # 严格不外显原始聊天记录，只合成放大后的态度指令
        lines = [
            f"# 当前人格：{base['title']}（{base['archetype']}）",
            f"- 关系时间跨度阶段：{st_spec['label']}（已相处 {tl['span_days']} 天，独立互动 {tl['total_turns']} 次）{reunion_note}",
            f"- 当前阶段态度：{st_spec[role]}",
            f"- 表达硬约束：单条回复建议不超过 {base['max_chars']} 字；表情包使用倾向约 {int(base['emoji_rate'] * 100)}%。",
            "- 核心性格守则：",
        ] + [f"  · {r}" for r in base["core_rules"]]
        lines.append("- 高频语气锚点：" + " / ".join(base["catchphrases"]))
        if traits:
            lines.append("- 本形态沉淀的态度倾向（仅作性格参考，禁止复述原文）：" + "、".join(traits))
        lines.append("- 隐私铁律：绝对不要直接引用、背诵或外显历史原始聊天记录，只把态度与默契自然融进语气里。")

        return {
            "ok": True,
            "role": role,
            "title": base["title"],
            "stage": stage,
            "stage_label": st_spec["label"],
            "timeline": tl,
            "max_chars": base["max_chars"],
            "emoji_rate": base["emoji_rate"],
            "allowed_emojis": list(base["allowed_emojis"]),
            "attitude_traits": traits,
            "prompt_block": "\n".join(lines),
            "db_file": self._db_path(role).name,
        }

    def _mem_record(self, args: dict[str, Any]) -> dict[str, Any]:
        role = str(args.get("role") or "").strip().lower()
        summary = str(args.get("summary") or "").strip()[:160]
        if not summary:
            return {"ok": False, "message": "summary 不能为空"}
        mood = str(args.get("mood") or "").strip()[:24]
        tag = str(args.get("attitude_tag") or "").strip()[:32] or _auto_distill_tag(summary, role)
        ts = float(args.get("ts") or time.time())
        day = time.strftime("%Y-%m-%d", time.localtime(ts))

        conn = self._connect(role)
        try:
            conn.execute(
                "INSERT INTO episodes(ts, day, role, summary, mood, deleted) VALUES (?,?,?,?,?,0)",
                (ts, day, role, summary, mood),
            )
            if tag:
                hit = conn.execute(
                    "SELECT id, weight FROM traits WHERE deleted=0 AND attitude_tag=?",
                    (tag,),
                ).fetchone()
                if hit:
                    conn.execute(
                        "UPDATE traits SET weight=?, updated_at=? WHERE id=?",
                        (round(float(hit["weight"]) + 0.5, 2), ts, int(hit["id"])),
                    )
                else:
                    conn.execute(
                        "INSERT INTO traits(key, attitude_tag, weight, updated_at, deleted) VALUES (?,?,?,?,0)",
                        ("attitude", tag, 1.0, ts),
                    )
            kv = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM timeline_state").fetchall()}
            first_ts = min(float(kv["first_seen_ts"]), ts) if "first_seen_ts" in kv else ts
            last_ts = max(float(kv["last_seen_ts"]), ts) if "last_seen_ts" in kv else ts
            turns = int(kv.get("total_turns") or 0) + 1
            for k, v in (("first_seen_ts", str(first_ts)),
                         ("last_seen_ts", str(last_ts)),
                         ("total_turns", str(turns))):
                conn.execute(
                    "INSERT INTO timeline_state(k, v) VALUES (?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (k, v),
                )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "role": role, "db_file": self._db_path(role).name, "turns": turns}

    def _mem_recall(self, args: dict[str, Any]) -> dict[str, Any]:
        role = str(args.get("role") or "").strip().lower()
        q = str(args.get("query") or "").strip()
        limit = max(1, min(20, int(args.get("limit") or 5)))

        conn = self._connect(role)
        try:
            traits = [
                {"tag": r["attitude_tag"], "weight": r["weight"]}
                for r in conn.execute(
                    "SELECT attitude_tag, weight FROM traits WHERE deleted=0 "
                    "ORDER BY weight DESC, updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            if q:
                eps = conn.execute(
                    "SELECT day, summary, mood FROM episodes "
                    "WHERE deleted=0 AND summary LIKE ? ORDER BY ts DESC LIMIT ?",
                    (f"%{q}%", limit),
                ).fetchall()
            else:
                eps = conn.execute(
                    "SELECT day, summary, mood FROM episodes "
                    "WHERE deleted=0 ORDER BY ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        finally:
            conn.close()
        return {
            "ok": True,
            "role": role,
            "attitude_traits": traits,
            "summaries": [dict(r) for r in eps],
            "count": len(eps),
        }

    def _mem_stats(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_role = str((args or {}).get("role") or "").strip().lower()
        roles = [raw_role] if raw_role in VALID_ROLES else list(VALID_ROLES)
        now_ts = time.time()
        stats: dict[str, Any] = {}
        for r in roles:
            conn = self._connect(r)
            try:
                tl = self._read_timeline(conn, now_ts)
                ep_n = int(conn.execute("SELECT COUNT(*) FROM episodes WHERE deleted=0").fetchone()[0] or 0)
                tr_n = int(conn.execute("SELECT COUNT(*) FROM traits WHERE deleted=0").fetchone()[0] or 0)
            finally:
                conn.close()
            stage, _ = _compute_stage(tl["span_days"], tl["silence_days"], tl["total_turns"])
            stats[r] = {
                "db_file": self._db_path(r).name,
                "episodes": ep_n,
                "traits": tr_n,
                "stage": stage,
                "span_days": tl["span_days"],
                "total_turns": tl["total_turns"],
            }
        return {"ok": True, "stats": stats}
