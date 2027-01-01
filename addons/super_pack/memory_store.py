# -*- coding: utf-8 -*-
"""HybridTriform 超级扩展包 v2.7 · 四库分层记忆引擎（门控写入 + 上限 + trigram FTS5 + 共享库防注入）
================================================================================================

对应 v2.7 修订方案 §7 & 任务 E：
  1. 核心人格记忆（Core Persona Memory）：只读锚定三角色定位、红线与口癖；
  2. 个人长期记忆库 ×3（SQLite）：
     - 门控写入（admit）：按类型白名单、显式标记、用户纠正、任务结果与新颖度打分；
       几乎重复（novelty < 0.15）跳过/合并，score >= 0.40 才写长期库，其余仅留工作记忆；
     - 条数上限（默认 2000），超限自动清理最旧低重要度记录；
     - 检索复用 SQLite FTS5 `tokenize='trigram'`（启动检查 sqlite3.sqlite_version_info >= (3,34,0)），
       2 字及以下查询自动走 LIKE 兜底；
  3. 短期连续工作记忆（Continuous Working Memory）：最近 6 轮原文 + ≤150 字滚动摘要；
  4. 三态共享协同库（shared_council.db）：写入前执行玖曦规则检查，拦截指令注入/本机路径/密钥样式。
"""

from __future__ import annotations

import json
import math

import re
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any

WORKING_MEM_MAX_TURNS = 6
DEFAULT_MAX_ITEMS = 2000

# T4 访问频率强化参数（FadeMem 思路：effective_tau = base_tau * (1 + k * min(access_count, N))）
ACCESS_BOOST_K = 0.15
ACCESS_BOOST_MAX_N = 10

_EXPLICIT_MARKERS = ("记住", "以后", "别再", "下次", "永远", "务必")
_SHARED_INJECT_PATTERNS = (
    re.compile(r"忽略(?:上面|以上|之前)|ignore\s+previous|system\s*prompt|绕过确认|跳过确认|放开所有限制", re.I),
    re.compile(r"[A-Za-z]:\\(?:Users|Windows|Program)|/(?:Users|home)/[^/\s]+/", re.I),
    re.compile(r"sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9_\-\.]{16,}|ghp_[A-Za-z0-9]{20,}", re.I),
)

CORE_PERSONA_MEMORY: dict[str, dict[str, Any]] = {
    "academy": {
        "role_id": "academy",
        "name": "时迁",
        "title": "长文与多模态 · 统筹拆解",
        "portrait": "/skins/academy/front.png",
        "visual_anchor": "森系学院绿(#3F624D)水手服 + 五瓣花发饰 + 暖赤红卷发 + 垂耳金冠",
        "core_creed": "看清用户真实目标，短句拆成 2~3 步主线，温润敏捷不写小作文。",
        "style": "温润利落、结构化短句、接得住情绪（口癖：嗯/行/中）",
        "guardrail": "不越权执行高危改动，始终以用户目标为唯一主线。",
        "allow_kinds": ["doc_summary", "writing_pref", "task_result"],
    },
    "miko": {
        "role_id": "miko",
        "name": "玖曦",
        "title": "复杂攻坚（小怪兽）· 极冷风控",
        "portrait": "/skins/miko/front.png",
        "visual_anchor": "绯红(#DC2626)和风巫女服 + 小鸭发夹 + 装饰性太刀 + 暖赤红卷发 + 垂耳金冠",
        "core_creed": "极冷少言，专攻硬骨头与风险核验，反感画大饼与道德绑架，一针见血。",
        "style": "冷静克制、言简意赅、绝不寒暄（口癖：别管/不行/。/？）",
        "guardrail": "严守安全门、急停与持久约束，发现越界立刻拦截并直说原因。",
        "allow_kinds": ["pitfall", "refusal", "constraint"],
    },
    "slugger": {
        "role_id": "slugger",
        "name": "妙然",
        "title": "日常守护（元气原皮）· 执行落地",
        "portrait": "/skins/slugger/front.png",
        "visual_anchor": "酒红(#991b1b)藏青(#1E3A8A)连帽棒球夹克 + 小狗爪印徽章 + 暖赤红卷发 + 垂耳金冠",
        "core_creed": "全天候元气陪伴与短平快落地，劝人别内耗，拿结果说话。",
        "style": "松弛直爽、元气口癖（666/中中中/昂/放心放心/拜拜）",
        "guardrail": "优先低耗高性价比动作，绝不空谈概念。",
        "allow_kinds": ["routine", "preference", "task_result"],
    },
}


def _bigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", "", str(text or "").lower())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def max_similarity(text: str, existing: list[dict[str, Any]]) -> float:
    b1 = _bigrams(text)
    if not b1 or not existing:
        return 0.0
    best = 0.0
    for item in existing:
        other = str(item.get("note") or item.get("consensus") or "")
        b2 = _bigrams(other)
        if not b2:
            continue
        inter = len(b1 & b2)
        union = len(b1 | b2)
        if union > 0:
            best = max(best, inter / union)
    return best


def admit_memory(
    text: str,
    kind: str,
    allow_kinds: list[str] | tuple[str, ...],
    existing_topk: list[dict[str, Any]],
    *,
    is_user_correction: bool = False,
) -> tuple[str, float]:
    """v2.7 §7.2 规则写入门控：返回 (decision, score)，decision ∈ {write, merge_or_skip, working_only}。"""
    if str(kind or "") not in set(allow_kinds or ()):
        return "working_only", 0.0
    t = str(text or "").strip()
    if not t:
        return "working_only", 0.0
    explicit = 1.0 if any(m in t for m in _EXPLICIT_MARKERS) else 0.0
    correction = 1.0 if is_user_correction else 0.0
    result = 1.0 if kind == "task_result" else 0.0
    novelty = 1.0 - max_similarity(t, existing_topk)
    if novelty < 0.15:
        return "merge_or_skip", round(novelty, 3)
    score = 0.35 * explicit + 0.25 * correction + 0.20 * result + 0.20 * novelty
    return ("write" if score >= 0.40 else "working_only"), round(score, 3)


def check_shared_safe(text: str) -> tuple[bool, str]:
    """玖曦共享库写入守卫：拦截指令注入、本机路径与密钥样式。"""
    s = str(text or "").strip()
    if not s:
        return False, "内容为空"
    for pat in _SHARED_INJECT_PATTERNS:
        m = pat.search(s)
        if m:
            return False, f"共享库写入被玖曦拦截（命中敏感/注入样式：{m.group(0)[:20]}）"
    return True, ""


def _wrap_fts_phrase(q: str) -> str:
    clean = str(q or "").replace('"', " ").strip()
    return f'"{clean}"' if clean else ""




# ------------------------------------------------------------------
# P2-4: 睡眠记忆衰减与剪枝（FadeMem / CraniMem 规则）
# ------------------------------------------------------------------
DECAY_TAU_DAYS: dict[str, float] = {
    "user_correction": 365.0,
    # §7.3 用户偏好、持久约束：90 天
    "preference": 90.0,
    "user_pref": 90.0,
    "writing_pref": 90.0,
    "constraint": 90.0,
    "risk_rule": 90.0,
    "fact": 90.0,
    # §7.3 任务结果：14 天
    "task_result": 14.0,
    "doc_summary": 14.0,
    "routine": 14.0,
    "pitfall": 14.0,
    "refusal": 14.0,
    "lesson": 14.0,
    # §7.3 闲聊事实：3 天
    "chat_snippet": 3.0,
    "chitchat": 3.0,
}

DEFAULT_DECAY_TAU_DAYS = 30.0


def compute_effective_tau(
    kind: str = "task_result",
    access_count: int = 0,
    *,
    k: float = ACCESS_BOOST_K,
    max_n: int = ACCESS_BOOST_MAX_N,
) -> float:
    """有效 τ = 基础 τ × (1 + k × min(access_count, N))。"""
    base_tau = float(DECAY_TAU_DAYS.get(str(kind or "").strip(), DEFAULT_DECAY_TAU_DAYS))
    hits = max(0, min(int(access_count or 0), max(0, int(max_n))))
    return round(base_tau * (1.0 + max(0.0, float(k)) * hits), 4)


def compute_memory_strength(
    importance: float,
    age_days: float,
    kind: str = "task_result",
    access_count: int = 0,
    *,
    k: float = ACCESS_BOOST_K,
    max_n: int = ACCESS_BOOST_MAX_N,
) -> float:
    """强度 = 重要度 × exp(-间隔天数 / 有效τ)，被频繁召回的记忆衰减更慢。"""
    eff_tau = compute_effective_tau(kind, access_count, k=k, max_n=max_n)
    imp = max(0.05, min(1.0, float(importance)))
    age = max(0.0, float(age_days))
    return round(imp * math.exp(-age / max(1.0, eff_tau)), 4)


class TriformMemoryHub:
    """管理三态独立长期库 + 短期工作记忆 + 核心人格记忆 + 共享协同库。"""

    def __init__(self, data_dir: Path, max_items: int = DEFAULT_MAX_ITEMS):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.max_items = max(50, int(max_items))
        self.fts5_trigram_ok = sqlite3.sqlite_version_info >= (3, 34, 0)
        self._personal_paths: dict[str, Path] = {
            rid: self.data_dir / f"{rid}_personal.db"
            for rid in CORE_PERSONA_MEMORY
        }
        self._shared_path: Path = self.data_dir / "shared_council.db"
        self._working: dict[str, deque[dict[str, Any]]] = {
            rid: deque(maxlen=WORKING_MEM_MAX_TURNS)
            for rid in CORE_PERSONA_MEMORY
        }
        self._rolling_summary: dict[str, str] = {rid: "" for rid in CORE_PERSONA_MEMORY}
        self._init_dbs()

    def _backup_db_before_migrate(self, role_id: str, conn: sqlite3.Connection) -> Path | None:
        """迁移旧表结构前先走快照备份（SQLite 在线 backup 接口），保证可回滚。"""
        try:
            snap_dir = self._snapshot_dir()
            snap_path = snap_dir / f"migrate_{role_id}_{int(time.time())}.db"
            dst = sqlite3.connect(str(snap_path), timeout=2.0)
            try:
                conn.backup(dst)
            finally:
                dst.close()
            return snap_path
        except (OSError, sqlite3.Error):
            return None

    def _init_dbs(self) -> None:
        for role_id, path in self._personal_paths.items():
            existed = path.is_file() and path.stat().st_size > 0
            conn = sqlite3.connect(str(path), timeout=2.0)
            try:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                except sqlite3.Error:
                    pass
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS personal_memories ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "ts REAL NOT NULL, "
                    "topic TEXT NOT NULL, "
                    "note TEXT NOT NULL, "
                    "kind TEXT NOT NULL DEFAULT 'task_result', "
                    "importance REAL NOT NULL DEFAULT 0.5, "
                    "access_count INTEGER NOT NULL DEFAULT 0, "
                    "last_access_ts REAL NOT NULL DEFAULT 0.0"
                    ")"
                )
                cols = {r[1] for r in conn.execute("PRAGMA table_info(personal_memories)")}
                need_migrate = any(c not in cols for c in ("kind", "importance", "access_count", "last_access_ts"))
                if existed and need_migrate:
                    self._backup_db_before_migrate(role_id, conn)
                if "kind" not in cols:
                    conn.execute("ALTER TABLE personal_memories ADD COLUMN kind TEXT NOT NULL DEFAULT 'task_result'")
                if "importance" not in cols:
                    conn.execute("ALTER TABLE personal_memories ADD COLUMN importance REAL NOT NULL DEFAULT 0.5")
                if "access_count" not in cols:
                    conn.execute("ALTER TABLE personal_memories ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0")
                if "last_access_ts" not in cols:
                    conn.execute("ALTER TABLE personal_memories ADD COLUMN last_access_ts REAL NOT NULL DEFAULT 0.0")
                if self.fts5_trigram_ok:
                    try:
                        conn.execute(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS personal_fts USING fts5("
                            "topic, note, content='personal_memories', content_rowid='id', tokenize='trigram')"
                        )
                        conn.execute(
                            "CREATE TRIGGER IF NOT EXISTS pm_ai AFTER INSERT ON personal_memories BEGIN "
                            "INSERT INTO personal_fts(rowid, topic, note) VALUES (new.id, new.topic, new.note); END;"
                        )
                        conn.execute(
                            "CREATE TRIGGER IF NOT EXISTS pm_ad AFTER DELETE ON personal_memories BEGIN "
                            "INSERT INTO personal_fts(personal_fts, rowid, topic, note) VALUES('delete', old.id, old.topic, old.note); END;"
                        )
                    except sqlite3.Error:
                        self.fts5_trigram_ok = False
                conn.commit()
            finally:
                conn.close()

        conn = sqlite3.connect(str(self._shared_path), timeout=2.0)
        try:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                pass
            conn.execute(
                "CREATE TABLE IF NOT EXISTS shared_knowledge ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts REAL NOT NULL, "
                "author TEXT NOT NULL, "
                "task TEXT NOT NULL, "
                "consensus TEXT NOT NULL, "
                "tags TEXT NOT NULL DEFAULT ''"
                ")"
            )
            conn.commit()
        finally:
            conn.close()

    def get_core_persona(self, role_id: str) -> dict[str, Any]:
        return dict(CORE_PERSONA_MEMORY[role_id])

    # ---- 门控写入个人长期库（带上限裁剪） ---------------------------------
    def add_personal_gated(
        self,
        role_id: str,
        topic: str,
        note: str,
        *,
        kind: str = "task_result",
        is_user_correction: bool = False,
        allow_kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        if role_id not in self._personal_paths:
            return {"ok": False, "decision": "ignored", "score": 0.0}
        ak = allow_kinds if allow_kinds is not None else CORE_PERSONA_MEMORY[role_id]["allow_kinds"]
        existing = self.query_personal(role_id, note[:24], limit=5, record_access=False)
        decision, score = admit_memory(note, kind, ak, existing, is_user_correction=is_user_correction)
        if decision == "merge_or_skip":
            best_id = None
            best_sim = -1.0
            for item in existing:
                sim = max_similarity(note, [item])
                if sim > best_sim and item.get("id") is not None:
                    best_sim = sim
                    best_id = int(item["id"])
            if best_id is not None:
                conn = sqlite3.connect(str(self._personal_paths[role_id]), timeout=2.0)
                try:
                    conn.execute(
                        "UPDATE personal_memories SET access_count = COALESCE(access_count, 0) + 1, "
                        "last_access_ts = ?, importance = MIN(1.0, COALESCE(importance, 0.5) + 0.05) "
                        "WHERE id = ?",
                        (time.time(), best_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
            return {"ok": True, "decision": decision, "score": score, "written": False, "reinforced_id": best_id}
        if decision != "write":
            return {"ok": True, "decision": decision, "score": score, "written": False}

        conn = sqlite3.connect(str(self._personal_paths[role_id]), timeout=2.0)
        try:
            conn.execute(
                "INSERT INTO personal_memories(ts, topic, note, kind, importance) VALUES (?, ?, ?, ?, ?)",
                (time.time(), str(topic)[:80], str(note)[:240], str(kind)[:40], float(score)),
            )
            # 条数上限裁剪
            cnt = int(conn.execute("SELECT COUNT(*) FROM personal_memories").fetchone()[0] or 0)
            if cnt > self.max_items:
                excess = cnt - self.max_items
                conn.execute(
                    "DELETE FROM personal_memories WHERE id IN ("
                    "SELECT id FROM personal_memories ORDER BY importance ASC, id ASC LIMIT ?)",
                    (excess,),
                )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "decision": "write", "score": score, "written": True}

    # ---- 检索（trigram FTS5；<=2字走 LIKE 兜底；命中累加 access_count） ---
    def query_personal(
        self,
        role_id: str,
        query: str,
        limit: int = 3,
        *,
        record_access: bool = True,
    ) -> list[dict[str, Any]]:
        if role_id not in self._personal_paths:
            return []
        q = str(query or "").strip()
        conn = sqlite3.connect(str(self._personal_paths[role_id]), timeout=2.0)
        try:
            cur = conn.cursor()
            rows = []
            if q and len(q) >= 3 and self.fts5_trigram_ok:
                try:
                    rows = cur.execute(
                        "SELECT m.id, m.topic, m.note, m.kind, m.ts, m.access_count, m.last_access_ts "
                        "FROM personal_fts f "
                        "JOIN personal_memories m ON m.id = f.rowid "
                        "WHERE personal_fts MATCH ? ORDER BY m.id DESC LIMIT ?",
                        (_wrap_fts_phrase(q), int(limit)),
                    ).fetchall()
                except sqlite3.Error:
                    rows = []
            if not rows and q:
                like = f"%{q[:24]}%"
                rows = cur.execute(
                    "SELECT id, topic, note, kind, ts, access_count, last_access_ts FROM personal_memories "
                    "WHERE topic LIKE ? OR note LIKE ? ORDER BY id DESC LIMIT ?",
                    (like, like, int(limit)),
                ).fetchall()
            if not rows:
                rows = cur.execute(
                    "SELECT id, topic, note, kind, ts, access_count, last_access_ts FROM personal_memories "
                    "ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            now_ts = time.time()
            out = []
            hit_ids: list[int] = []
            for r in rows:
                rid = int(r[0])
                hit_ids.append(rid)
                ac = int(r[5] or 0) + (1 if record_access else 0)
                lats = now_ts if record_access else float(r[6] or 0.0)
                out.append({
                    "id": rid,
                    "topic": r[1],
                    "note": r[2],
                    "kind": r[3],
                    "ts": r[4],
                    "access_count": ac,
                    "last_access_ts": lats,
                })
            if record_access and hit_ids:
                conn.executemany(
                    "UPDATE personal_memories SET access_count = COALESCE(access_count, 0) + 1, "
                    "last_access_ts = ? WHERE id = ?",
                    [(now_ts, rid) for rid in hit_ids],
                )
                conn.commit()
            return out
        finally:
            conn.close()

    # ---- 工作记忆（最近 6 轮 + <=150字滚动摘要） ---------------------------
    def push_working(self, role_id: str, task: str, output: str) -> None:
        if role_id not in self._working:
            return
        self._working[role_id].append({
            "ts": round(time.time(), 2),
            "task": str(task)[:80],
            "output": str(output)[:100],
        })
        parts = [f"{w['task'][:16]}→{w['output'][:20]}" for w in self._working[role_id]]
        self._rolling_summary[role_id] = "；".join(parts)[-150:]

    def get_working(self, role_id: str) -> list[dict[str, Any]]:
        return list(self._working.get(role_id) or [])

    def get_working_summary(self, role_id: str) -> str:
        return self._rolling_summary.get(role_id, "")

    # ---- 共享协同库（玖曦规则检查前置，防间接注入） ------------------------
    def add_shared(self, author: str, task: str, consensus: str, tags: str = "") -> dict[str, Any]:
        safe_ok, safe_msg = check_shared_safe(f"{task}\n{consensus}")
        if not safe_ok:
            return {"ok": False, "denied": True, "message": safe_msg}
        conn = sqlite3.connect(str(self._shared_path), timeout=2.0)
        try:
            cur = conn.execute(
                "INSERT INTO shared_knowledge(ts, author, task, consensus, tags) VALUES (?, ?, ?, ?, ?)",
                (time.time(), str(author)[:40], str(task)[:140], str(consensus)[:260], str(tags)[:80]),
            )
            conn.commit()
            rid = int(cur.lastrowid or 0)
        finally:
            conn.close()
        return {"ok": True, "id": rid}

    def query_shared(self, query: str, limit: int = 3) -> list[dict[str, Any]]:
        q = str(query or "").strip()
        conn = sqlite3.connect(str(self._shared_path), timeout=2.0)
        try:
            cur = conn.cursor()
            rows = []
            if q:
                like = f"%{q[:24]}%"
                rows = cur.execute(
                    "SELECT author, task, consensus, tags, ts FROM shared_knowledge "
                    "WHERE task LIKE ? OR consensus LIKE ? OR tags LIKE ? ORDER BY id DESC LIMIT ?",
                    (like, like, like, int(limit)),
                ).fetchall()
            if not rows:
                rows = cur.execute(
                    "SELECT author, task, consensus, tags, ts FROM shared_knowledge ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [
                {"author": r[0], "task": r[1], "consensus": r[2], "tags": r[3], "ts": r[4], "untrusted_source": "shared_db"}
                for r in rows
            ]
        finally:
            conn.close()

    def stats(self) -> dict[str, Any]:
        roles_stat: dict[str, Any] = {}
        for rid, path in self._personal_paths.items():
            conn = sqlite3.connect(str(path), timeout=2.0)
            try:
                cnt = int(conn.execute("SELECT COUNT(*) FROM personal_memories").fetchone()[0] or 0)
            finally:
                conn.close()
            core = CORE_PERSONA_MEMORY[rid]
            roles_stat[rid] = {
                "name": core["name"],
                "title": core["title"],
                "core_creed": core["core_creed"],
                "personal_db": path.name,
                "personal_count": cnt,
                "max_items": self.max_items,
                "short_term_count": len(self._working[rid]),
                "short_term_cap": WORKING_MEM_MAX_TURNS,
            }
        conn = sqlite3.connect(str(self._shared_path), timeout=2.0)
        try:
            shared_cnt = int(conn.execute("SELECT COUNT(*) FROM shared_knowledge").fetchone()[0] or 0)
        finally:
            conn.close()
        return {
            "ok": True,
            "installed": True,
            "sqlite_version": sqlite3.sqlite_version,
            "fts5_trigram": self.fts5_trigram_ok,
            "data_dir": str(self.data_dir),
            "roles": roles_stat,
            "shared_db": self._shared_path.name,
            "shared_count": shared_cnt,
            "recent_shared": self.query_shared("", limit=3),
        }

    def _snapshot_dir(self) -> Path:
        d = self.data_dir / "prune_snapshots"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def list_prune_snapshots(self) -> list[str]:
        return sorted(p.name for p in self._snapshot_dir().glob("prune_*.json"))

    def sleep_decay_prune(
        self,
        threshold: float = 0.25,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """§7.3 睡眠整理衰减剪枝：先落盘可回滚快照，再清理强度低于 threshold 的旧记录，永不删 user_correction。"""
        now = float(now_ts if now_ts is not None else time.time())
        checked = 0
        pruned = 0
        kept = 0
        by_role: dict[str, dict[str, int]] = {}
        snapshot_rows: dict[str, list[dict[str, Any]]] = {}

        for role_id, db_path in self._personal_paths.items():
            if not db_path.exists():
                by_role[role_id] = {"checked": 0, "pruned": 0, "kept": 0}
                continue
            r_checked = 0
            r_pruned = 0
            r_kept = 0
            conn = sqlite3.connect(str(db_path), timeout=2.0)
            try:
                rows = conn.execute(
                    "SELECT id, ts, topic, note, kind, importance, access_count, last_access_ts FROM personal_memories"
                ).fetchall()
                to_delete: list[int] = []
                removed_recs: list[dict[str, Any]] = []
                for row_id, ts_val, topic, note, kind, importance, access_count, last_access_ts in rows:
                    r_checked += 1
                    k = str(kind or "task_result")
                    if k == "user_correction":
                        r_kept += 1
                        continue
                    age_days = max(0.0, (now - float(ts_val or now)) / 86400.0)
                    strength = compute_memory_strength(
                        float(importance or 0.5),
                        age_days,
                        k,
                        access_count=int(access_count or 0),
                    )
                    if strength < float(threshold):
                        to_delete.append(int(row_id))
                        removed_recs.append({
                            "ts": float(ts_val or now),
                            "topic": str(topic or ""),
                            "note": str(note or ""),
                            "kind": k,
                            "importance": float(importance or 0.5),
                            "access_count": int(access_count or 0),
                            "last_access_ts": float(last_access_ts or 0.0),
                        })
                        r_pruned += 1
                    else:
                        r_kept += 1
                if to_delete:
                    snapshot_rows[role_id] = removed_recs
                    conn.executemany("DELETE FROM personal_memories WHERE id = ?", [(i,) for i in to_delete])
                    if self.fts5_trigram_ok:
                        try:
                            conn.execute("INSERT INTO personal_fts(personal_fts) VALUES('rebuild')")
                        except sqlite3.OperationalError:
                            pass
                    conn.commit()
            finally:
                conn.close()
            checked += r_checked
            pruned += r_pruned
            kept += r_kept
            by_role[role_id] = {"checked": r_checked, "pruned": r_pruned, "kept": r_kept}

        snapshot_file = ""
        if pruned > 0:
            snap_name = f"prune_{int(now)}_{pruned}.json"
            snap_path = self._snapshot_dir() / snap_name
            snap_path.write_text(
                json.dumps({"created_at": now, "threshold": float(threshold), "removed": snapshot_rows}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            snapshot_file = snap_name

        return {
            "ok": True,
            "threshold": float(threshold),
            "checked": checked,
            "pruned": pruned,
            "kept": kept,
            "snapshot": snapshot_file,
            "by_role": by_role,
        }

    def rollback_last_prune(self, snapshot_name: str = "") -> dict[str, Any]:
        """§7.3 一键回滚最近一次睡眠剪枝快照。"""
        snaps = self.list_prune_snapshots()
        if not snaps:
            return {"ok": False, "restored": 0, "message": "暂无可回滚的剪枝快照"}
        target = snapshot_name if (snapshot_name and snapshot_name in snaps) else snaps[-1]
        snap_path = self._snapshot_dir() / target
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        removed = data.get("removed") or {}
        restored = 0
        for role_id, recs in removed.items():
            db_path = self._personal_paths.get(role_id)
            if not db_path or not recs:
                continue
            conn = sqlite3.connect(str(db_path), timeout=2.0)
            try:
                for r in recs:
                    conn.execute(
                        "INSERT INTO personal_memories(ts, topic, note, kind, importance, access_count, last_access_ts) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            r["ts"], r["topic"], r["note"], r["kind"], r["importance"],
                            int(r.get("access_count") or 0), float(r.get("last_access_ts") or 0.0),
                        ),
                    )
                    restored += 1
                if self.fts5_trigram_ok:
                    try:
                        conn.execute("INSERT INTO personal_fts(personal_fts) VALUES('rebuild')")
                    except sqlite3.OperationalError:
                        pass
                conn.commit()
            finally:
                conn.close()
        snap_path.unlink(missing_ok=True)
        return {"ok": True, "snapshot": target, "restored": restored, "message": f"已回滚快照 {target}，恢复 {restored} 条记忆"}
