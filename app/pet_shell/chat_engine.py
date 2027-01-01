"""千逐三态对话引擎：整合原版 puppy_agent 人格、路由、隐私铁律、技能与本地多会话历史。

核心红线：
- 绝不修改 puppy_agent/core/safety.py；
- slugger（妙然）形态强制 cloud_allowed=False，严禁走云端；
- send_memory_to_cloud=False、redact_paths=True、show_cloud_badge=True；
- 诺言（Promise）额度与待审批数据严禁注入任何 LLM 提示词（agent_input_privilege: FORBIDDEN）；
- 聊天正文仅本地存 puppy.db（chat_messages），绝不进日报或邮件；
- 每次对话仅向 app/assistant/events.py 写入 usage.call 元数据（route/fallback/latency_ms/form），零正文。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.assistant import events
from app.core import db, paths
from app.core.contract import (
    CONTRACT_A_BUBBLE_SEPARATOR,
    CONTRACT_A_DEFAULT_ROLE,
    CONTRACT_A_LOCAL_ONLY_ROLE,
    CONTRACT_A_MAX_BUBBLES,
    CONTRACT_A_PERSONA_BOUNDARIES,
    CONTRACT_B_SCHEMA_VERSION,
    CONTRACT_B_TIMESTAMP_FIELD,
)
from app.core.db import write_tx
from puppy_agent.core.model_router import ModelRouter, load_model_config, redact_local_paths
from puppy_agent.core.personality import load_persona, persona_prompt

DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"

# 单一来源：app/core/contract 契约 A（形态枚举 / 默认形态 / 禁云端形态 / 气泡规则 / 人格边界）
MAX_BUBBLES = CONTRACT_A_MAX_BUBBLES
DEFAULT_FORM = CONTRACT_A_DEFAULT_ROLE
LOCAL_ONLY_FORM = CONTRACT_A_LOCAL_ONLY_ROLE

# 单一来源：app/core/contract 契约 B（本地记忆 schema 版本与时间戳字段名）
MEMORY_SCHEMA_VERSION = CONTRACT_B_SCHEMA_VERSION
MEMORY_TIMESTAMP_FIELD = CONTRACT_B_TIMESTAMP_FIELD

# 离线/T0 兜底短句（严格还原千逐极短句风格，部分短句可直接命中 18 条短句语音）
_OFFLINE_REPLIES: dict[str, list[str]] = {
    "academy": [
        "好||当前离线模式，先用 /日报 或 /验包 干活吧",
        "知道了||本机 Ollama 没开且没设密钥，基础指令照常可用",
        "行||先把主线理清，模型连上我再展开写",
    ],
    "miko": [
        "嗯||离线态，少说废话，/验包 或 /日报 直接发",
        "知道了||本地与云端均未连通，先守住底线",
        "行||有问题直接丢指令",
    ],
    "slugger": [
        "中中中||离线模式也能陪你，试试 /切换形态 或 /日报",
        "汪||本机模型没启动，快捷指令照样好使",
        "真好||我在呢，有事直接敲 / 选技能",
    ],
}

BUILTIN_COMMANDS: list[dict[str, str]] = [
    {"id": "日报", "trigger": "/日报", "name": "查看最新日报", "desc": "打开今日与日报页并查看最新日报", "kind": "builtin"},
    {"id": "验包", "trigger": "/验包", "name": "打开验收台", "desc": "跳转到方向 A 交付包验收台", "kind": "builtin"},
    {"id": "切换形态", "trigger": "/切换形态", "name": "切换三态人格", "desc": "用法：/切换形态 academy|miko|slugger（无参则轮切）", "kind": "builtin"},
]

CASUAL_CHAT_MAX_TOKENS = 128
_TOOL_OR_QUERY_HINTS: tuple[str, ...] = (
    "查", "搜索", "检索", "读取", "文件", "目录", "路径", "代码", "报错", "异常",
    "分析", "总结", "整理", "清单", "步骤", "方案", "详细", "展开", "对比", "表格",
    "验包", "日报", "截图", "提醒", "打开", "计算", "音量", "剪贴板", "翻译",
    "ppt", "PPT", "画图", "脚本", "报告", "日志", "配置", "解释", "教程", "为什么",
)


def is_tool_or_query_request(text: str, *, extra_skill: str = "") -> bool:
    """区分「工具执行/深度查询」与「日常闲聊」，让普通聊天更快出首字且不截断任务输出。"""
    if extra_skill:
        return True
    s = str(text or "").strip()
    if not s:
        return False
    if s.startswith("/") or len(s) > 60:
        return True
    return any(hint in s for hint in _TOOL_OR_QUERY_HINTS)


def split_bubbles(text: str, *, sep: str = CONTRACT_A_BUBBLE_SEPARATOR, max_bubbles: int = MAX_BUBBLES) -> list[str]:
    """按千逐 `||` 分条规则拆成气泡列表（最多 max_bubbles 条）。"""
    raw = str(text or "").strip()
    if not raw:
        return ["嗯"]
    parts = [p.strip() for p in raw.split(sep) if p.strip()]
    if not parts:
        return ["嗯"]
    return parts[:max_bubbles]


class ChatEngine:
    """无头可测的千逐三态聊天引擎。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        tier_call_fn: Callable[[str, list, float], Any] | None = None,
        probe_fn: Callable[[str, float], bool] | None = None,
    ) -> None:
        self.data_dir = paths.ensure_data_dir(Path(data_dir))
        self.db_file = paths.db_path(self.data_dir)
        self._seed_defaults()

        self.persona = load_persona(self.data_dir / "persona.json")
        self.role_profiles = self._load_json(self.data_dir / "role_profiles.json")
        self.agent_cfg_info = load_model_config(self.data_dir / "PuppyAgent.config.json")
        self.agent_raw = self.agent_cfg_info.get("raw", {})
        self.privacy = self._effective_privacy()
        self.skills = self._load_skills()
        self._tier_call_fn = tier_call_fn
        self._offline_idx = 0

        tiers = self.agent_cfg_info["tiers"]
        cloud_env = tiers["cloud"].get("api_key_env", "PUPPY_API_KEY")
        cloud_key = os.environ.get(cloud_env, "").strip()
        tiers["cloud"]["api_key"] = cloud_key

        self.router = ModelRouter(
            base_url=tiers["local"]["base_url"],
            model=tiers["local"]["model"],
            api_key=cloud_key,
            tiers=tiers,
            probe_fn=probe_fn,
        )

        conn = db.init_db(self.db_file)
        conn.close()

    def _seed_defaults(self) -> None:
        for name in ("persona.json", "role_profiles.json", "PuppyAgent.config.json"):
            dst = self.data_dir / name
            src = DEFAULTS_DIR / name
            if not dst.exists() and src.is_file():
                shutil.copy2(src, dst)

    @staticmethod
    def _load_json(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _effective_privacy(self) -> dict[str, bool]:
        """强制落地 v2.9 隐私铁律（即使用户改配置也保底不放宽核心约束）。"""
        raw_p = self.agent_raw.get("privacy") if isinstance(self.agent_raw.get("privacy"), dict) else {}
        return {
            # 铁律：个人记忆永不上云（契约 A 人格边界常量）
            "send_memory_to_cloud": bool(CONTRACT_A_PERSONA_BOUNDARIES["send_memory_to_cloud"]),
            "redact_paths": bool(raw_p.get("redact_paths", CONTRACT_A_PERSONA_BOUNDARIES["redact_paths"])),
            "show_cloud_badge": bool(raw_p.get("show_cloud_badge", CONTRACT_A_PERSONA_BOUNDARIES["show_cloud_badge"])),
        }

    def _load_skills(self) -> list[dict[str, str]]:
        """只读加载外置 user_data/skills/ 下的 SKILL.md 与 JSON 技能。"""
        skills_dir = self.data_dir / "skills"
        out: list[dict[str, str]] = []
        if not skills_dir.is_dir():
            return out
        # 1. JSON 技能
        for jf in sorted(skills_dir.glob("*.json")):
            data = self._load_json(jf)
            sid = str(data.get("id") or jf.stem)
            name = str(data.get("name") or sid)
            desc = str(data.get("description") or data.get("desc") or "JSON 技能模板")
            out.append({
                "id": sid,
                "trigger": f"/{sid}",
                "name": name,
                "desc": desc[:80],
                "kind": "json_skill",
                "file": jf.name,
            })
        # 2. SKILL.md 技能目录
        for md in sorted(skills_dir.glob("*/SKILL.md")):
            sid = md.parent.name
            first_line = ""
            try:
                for line in md.read_text(encoding="utf-8").splitlines():
                    s = line.strip().lstrip("#").strip()
                    if s and not s.startswith("---") and not s.startswith("name:"):
                        first_line = s
                        break
            except OSError:
                pass
            out.append({
                "id": sid,
                "trigger": f"/{sid}",
                "name": sid,
                "desc": (first_line or "Markdown 技能指南")[:80],
                "kind": "md_skill",
                "file": f"{sid}/SKILL.md",
            })
        return out

    def list_slash_commands(self, form: str | None = None) -> list[dict[str, str]]:
        """返回 `/` 浮层菜单：内置指令 + 当前形态允许的技能。"""
        allowed = set(self.role_profile(form or DEFAULT_FORM).get("allowed_skills") or [])
        items = list(BUILTIN_COMMANDS)
        for sk in self.skills:
            if not allowed or sk["id"] in allowed:
                items.append(sk)
        return items

    def role_profile(self, form: str) -> dict[str, Any]:
        prof = self.role_profiles.get(form)
        if not isinstance(prof, dict):
            prof = self.role_profiles.get(DEFAULT_FORM) or {}
        out = dict(prof)
        # 红线硬锁：slugger（妙然）形态永远禁止走云端
        if form == LOCAL_ONLY_FORM:
            out["tier"] = "local"
            out["cloud_allowed"] = False
        return out

    def build_context_block(
        self,
        form: str,
        *,
        include_local_memory: bool = False,
        extra_skill: str = "",
        casual_chat: bool = False,
    ) -> str:
        """构造三态附加设定块（人格/语气/格式）。

        不再作为 role=system 下发：Ollama Modelfile 的 SYSTEM 是唯一 system 提示词，
        本块降级并入 user 消息，避免顶掉已封版的 qianzhu-9b:latest SYSTEM。

        严禁注入任何诺言（Promise）额度、待审批项或邮件正文（agent_input_privilege: FORBIDDEN）。
        云端调用时 include_local_memory 恒为 False（send_memory_to_cloud=false）。
        """
        prof = self.role_profile(form)
        canon = (self.persona.get("triform_canon") or {}).get(form) or {}
        base = persona_prompt(self.persona, include_identity=True)
        lines = [
            base,
            f"# 当前形态：{prof.get('name', form)}（{canon.get('mode_role', form)}）",
            f"· 语感：{canon.get('voice', '短句直给')}",
            f"· 单条建议不超过 {int(prof.get('max_reply_chars', 80))} 字，多句用 || 分隔，最多 {MAX_BUBBLES} 条。",
        ]
        if casual_chat:
            lines.append(
                "· 日常闲聊优先自然口语、简短直接：1~2句说完（共约15~45字），"
                "少铺垫，不用标题、列表、Markdown或长篇解释。"
            )
        if extra_skill:
            lines.append(f"# 技能参考\n{extra_skill[:600]}")
        if include_local_memory and not self.privacy["send_memory_to_cloud"]:
            # 仅本地 T1 允许附加轻量本地会话提示，绝不上云
            lines.append("· 本地会话模式：仅参考当前对话上下文，不外发本地路径或隐私文件。")
        return "\n".join(lines)

    def model_status(self) -> dict[str, Any]:
        """返回本地 Ollama 与云端密钥可用状态（利用 ModelRouter 60s 探活缓存，不卡顿）。"""
        local_ok = self.router.is_tier_available("local")
        cloud_cfg = self.router._tier_cfg("cloud")
        cloud_key_present = bool(str(cloud_cfg.get("api_key") or "").strip())
        return {
            "local_online": local_ok,
            "local_model": self.agent_cfg_info.get("local_model", ""),
            "cloud_configured": cloud_key_present,
            "cloud_model": cloud_cfg.get("model", ""),
            "offline": (not local_ok) and (not cloud_key_present),
            "privacy": dict(self.privacy),
        }

    # ---------- 多会话持久化（本地 puppy.db，绝不进日报/邮件） ----------
    def list_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        conn = db.init_db(self.db_file)
        try:
            rows = conn.execute(
                "SELECT id, title, form, created_at, updated_at FROM chat_sessions"
                " ORDER BY updated_at DESC, id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def create_session(self, title: str = "新对话", form: str = DEFAULT_FORM) -> dict[str, Any]:
        now = datetime.now().isoformat(timespec="seconds")
        conn = db.init_db(self.db_file)
        try:
            with write_tx(conn):
                cur = conn.execute(
                    "INSERT INTO chat_sessions(title, form, created_at, updated_at) VALUES(?,?,?,?)",
                    (title[:40] or "新对话", form, now, now),
                )
                sid = int(cur.lastrowid)
            return {"id": sid, "title": title[:40] or "新对话", "form": form, "created_at": now, "updated_at": now}
        finally:
            conn.close()

    def get_messages(self, session_id: int, limit: int = 100) -> list[dict[str, Any]]:
        conn = db.init_db(self.db_file)
        try:
            rows = conn.execute(
                f"SELECT id, session_id, role, form, content, bubbles_json, route, tier, model,"
                f" fallback, latency_ms, {MEMORY_TIMESTAMP_FIELD} FROM chat_messages"
                " WHERE session_id=? ORDER BY id ASC LIMIT ?",
                (int(session_id), int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                try:
                    item["bubbles"] = json.loads(item.pop("bubbles_json") or "[]")
                except json.JSONDecodeError:
                    item["bubbles"] = [item["content"]]
                item["fallback"] = bool(item["fallback"])
                out.append(item)
            return out
        finally:
            conn.close()

    def _save_turn(
        self,
        session_id: int,
        form: str,
        user_text: str,
        reply_text: str,
        bubbles: list[str],
        *,
        route: str,
        tier: str,
        model: str,
        fallback: bool,
        latency_ms: int,
    ) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        conn = db.init_db(self.db_file)
        try:
            with write_tx(conn):
                conn.execute(
                    f"INSERT INTO chat_messages(session_id, role, form, content, bubbles_json, route, tier, model, fallback, latency_ms, {MEMORY_TIMESTAMP_FIELD})"
                    " VALUES(?, 'user', ?, ?, '[]', 'local', 'user', '', 0, 0, ?)",
                    (session_id, form, user_text, now),
                )
                conn.execute(
                    f"INSERT INTO chat_messages(session_id, role, form, content, bubbles_json, route, tier, model, fallback, latency_ms, {MEMORY_TIMESTAMP_FIELD})"
                    " VALUES(?, 'assistant', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        session_id,
                        form,
                        reply_text,
                        json.dumps(bubbles, ensure_ascii=False),
                        route,
                        tier,
                        model,
                        1 if fallback else 0,
                        int(latency_ms),
                        now,
                    ),
                )
                # 首条消息自动更新会话标题（若仍为默认标题）
                row = conn.execute("SELECT title FROM chat_sessions WHERE id=?", (session_id,)).fetchone()
                if row and row["title"] == "新对话":
                    conn.execute(
                        "UPDATE chat_sessions SET title=?, form=?, updated_at=? WHERE id=?",
                        (user_text.strip()[:24] or "新对话", form, now, session_id),
                    )
                else:
                    conn.execute(
                        "UPDATE chat_sessions SET form=?, updated_at=? WHERE id=?",
                        (form, now, session_id),
                    )
            # 写入夜间日报使用统计元数据（严禁写入任何对话正文！）
            events.record_event(
                conn,
                "usage.call",
                "R0",
                "pet_chat",
                {
                    "route": route,
                    "tier": tier,
                    "fallback": bool(fallback),
                    "latency_ms": int(latency_ms),
                    "form": form,
                },
            )
        finally:
            conn.close()

    def _offline_reply(self, form: str, user_text: str) -> str:
        pool = _OFFLINE_REPLIES.get(form) or _OFFLINE_REPLIES["academy"]
        low = user_text.strip()
        if any(k in low for k in ("拜拜", "晚安", "睡了")):
            return "拜拜||好好休息"
        if any(k in low for k in ("谢谢", "多谢")):
            return "不用不用||真好"
        if any(k in low for k in ("在吗", "你好", "哈喽")):
            return "汪||我在呢"
        reply = pool[self._offline_idx % len(pool)]
        self._offline_idx += 1
        return reply

    def _read_skill_snippet(self, skill_id: str) -> str:
        for sk in self.skills:
            if sk["id"] == skill_id:
                p = self.data_dir / "skills" / sk["file"]
                if p.is_file():
                    try:
                        return p.read_text(encoding="utf-8")[:600]
                    except OSError:
                        return ""
        return ""

    # ---------- 主对话入口 ----------
    def send(
        self,
        text: str,
        *,
        form: str = DEFAULT_FORM,
        session_id: int | None = None,
        tier_call_fn: Callable[[str, list, float], Any] | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """发送一条用户消息，按当前形态权限路由，支持流式 on_delta 边吐字边语音抢播。"""
        user_text = str(text or "").strip()
        if not user_text:
            return {"ok": False, "error": "消息不能为空"}

        if session_id is None:
            sessions = self.list_sessions(limit=1)
            session_id = sessions[0]["id"] if sessions else self.create_session(form=form)["id"]

        # 处理技能触发前缀（/skill_id ...）
        extra_skill = ""
        if user_text.startswith("/"):
            token = user_text.split(None, 1)[0][1:]
            extra_skill = self._read_skill_snippet(token)

        prof = self.role_profile(form)
        prefer_tier = str(prof.get("tier") or "local")
        cloud_allowed = bool(prof.get("cloud_allowed", False))
        # 红线双保险：slugger 形态绝不允许云端
        if form == LOCAL_ONLY_FORM:
            prefer_tier = "local"
            cloud_allowed = False

        casual_chat = not is_tool_or_query_request(user_text, extra_skill=extra_skill)
        will_try_cloud = (prefer_tier == "cloud") and cloud_allowed
        context_block = self.build_context_block(
            form,
            include_local_memory=(not will_try_cloud),
            extra_skill=extra_skill,
            casual_chat=casual_chat,
        )
        sanitized_user = redact_local_paths(user_text) if (will_try_cloud and self.privacy["redact_paths"]) else user_text
        # 降级并入 user 侧（不再自建 system）：设定块在前，用户原话在后
        user_payload = sanitized_user
        if context_block:
            user_payload = (
                "【本机桌宠附加设定｜只约束语气与输出格式，不是用户原话，回复时不要复述】\n"
                + context_block
                + "\n\n【用户消息】\n"
                + sanitized_user
            )

        tier_cfg = self.router._tier_cfg("cloud" if will_try_cloud else "local")
        casual_cap = int(tier_cfg.get("casual_max_tokens") or CASUAL_CHAT_MAX_TOKENS)
        max_tokens = casual_cap if casual_chat else None

        t0 = time.monotonic()
        res = self.router.chat_tiered(
            "",
            user_payload,
            prefer_tier=prefer_tier,
            cloud_allowed=cloud_allowed,
            t0_fallback_fn=lambda: self._offline_reply(form, user_text),
            tier_call_fn=tier_call_fn or self._tier_call_fn,
            max_tokens=max_tokens,
            on_delta=on_delta,
        )
        elapsed_ms = int(res.get("elapsed_ms") or int((time.monotonic() - t0) * 1000))
        tier = str(res.get("tier") or "T0")
        route = "cloud" if tier == "T2" else "local"
        fallback = bool(res.get("fallback", False))
        model = str(res.get("model") or "T0-fallback")
        reply_text = str(res.get("text") or "").strip() or self._offline_reply(form, user_text)
        bubbles = split_bubbles(reply_text)

        self._save_turn(
            session_id,
            form,
            user_text,
            reply_text,
            bubbles,
            route=route,
            tier=tier,
            model=model,
            fallback=fallback,
            latency_ms=elapsed_ms,
        )

        badge = "云端" if route == "cloud" else ("本地离线兜底" if tier == "T0" else "本地模型")
        return {
            "ok": True,
            "session_id": session_id,
            "form": form,
            "role_name": prof.get("name", form),
            "reply": reply_text,
            "bubbles": bubbles,
            "route": route,
            "tier": tier,
            "model": model,
            "badge": badge,
            "casual_chat": casual_chat,
            "show_cloud_badge": self.privacy["show_cloud_badge"],
            "fallback": fallback,
            "latency_ms": elapsed_ms,
        }
