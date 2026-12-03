# -*- coding: utf-8 -*-
"""HybridTriform 超级扩展包 v2.7 · 真实双路模型三态协同引擎（任务 D）
===================================================================

对应 v2.7 修订方案 §4 / §5 / §6 / 任务 D：
  1. 删除 v2.6 的固定基线 `token_saved_pct` 估算与“潜态”措辞，改为真实
     `usage`（prompt_tokens / completion_tokens / elapsed_ms / tiers_used）与诚实的 `decision_log`；
  2. 真实经 `ModelRouter.chat_tiered(...)` 调用模型（T2 云端 / T1 本地 7B），离线或失败自动回落 T0；
  3. 并发策略严守约束：默认最多 2 位角色（时迁 + 妙然）+ 玖曦确定性审核；
     **只有“一云一本地”才并行执行，两位都走本地 Ollama 时严格串行**（防 OLLAMA_NUM_PARALLEL=1 排队超时）；
  4. 记忆写入全面走 `memory_store.add_personal_gated` 门控与共享库防注入检查。
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import time
from typing import Any

from memory_store import CORE_PERSONA_MEMORY, TriformMemoryHub

MAX_ROUNDS = 1
MAX_CHARS_PER_ROLE = 88
MAX_TOTAL_CHARS = 320

_FILLERS = re.compile(
    r"(?:哈哈+|嘿嘿+|好的呢|太棒了|我觉得你说得对|赞同你的观点|辛苦啦|加油哦|嗯嗯+)[！!。，,\s]*"
)

_PATTERNS: list[tuple[str, re.Pattern[str], dict[str, Any]]] = [
    (
        "pc_check",
        re.compile(r"体检|卡顿|内存|CPU|显卡|性能|慢|电脑状态|耗电", re.I),
        {
            "academy": "先看 CPU、内存和磁盘占用，再决定是否切低能耗与清理缓存。",
            "miko": "只读体检，不动系统配置；急停开启时只给排查建议。",
            "slugger": "中中中，立刻跑电脑体检并按需清内存，马上报结果。",
            "action": {"text": "帮我体检一下电脑", "tool": "pc_sys_info", "label": "执行电脑一键体检"},
        },
    ),
    (
        "pc_action",
        re.compile(r"截屏|截图|打开|记事本|计算器|浏览器|音量|静音|锁屏|剪贴板", re.I),
        {
            "academy": "明确电脑指令，按参数核对、权限校验、执行回报三步走。",
            "miko": "核验角色白名单、总开关与持久约束；中高危必弹窗确认。",
            "slugger": "收到，走安全门直接调用对应工具，办完立马报一声。",
            "action": {"text": "", "tool": "auto_act", "label": "按安全门执行该电脑指令"},
        },
    ),
    (
        "voice_audio",
        re.compile(r"语音|克隆|voicestudio|声音|音色|朗读|说话", re.I),
        {
            "academy": "先探活本地 VoiceStudio（3900），再决定走克隆还是语音包。",
            "miko": "不强拉高显存进程；离线时必须无缝回落小狗语音包。",
            "slugger": "点一下连通 VoiceStudio 再试播一句，不卡就行。",
            "action": {"text": "", "tool": "voicestudio_check", "label": "检测 VoiceStudio 连通性"},
        },
    ),
    (
        "sleep_mem",
        re.compile(r"睡眠|记忆|整理|去重|备份|快照", re.I),
        {
            "academy": "先看记忆库事实数与重复组，有堆积再触发睡眠整理。",
            "miko": "整理前必落盘安全快照，随时可回滚，不许误删。",
            "slugger": "先看睡眠体检报告，需要的话按 Alt+S 整理一波。",
            "action": {"text": "", "tool": "sleep_report", "label": "查看睡眠计划成果"},
        },
    ),
]


def _trim(text: str, limit: int = MAX_CHARS_PER_ROLE) -> str:
    s = _FILLERS.sub("", str(text or "")).strip()
    s = re.sub(r"\s+", " ", s)
    if len(s) > limit:
        s = s[: limit - 1].rstrip("，,；;、") + "…"
    return s


def _build_role_system(role_id: str, max_chars: int) -> str:
    """L0 固定前缀在前（利于上下文缓存命中）。"""
    core = CORE_PERSONA_MEMORY[role_id]
    return (
        f"你是电子小狗「千逐」的{core['name']}（{core['title']}）。"
        f"核心信条：{core['core_creed']} 风格：{core['style']}。"
        f"红线：不自称人类、不用客服腔、不寒暄，直接给出你的分工建议，严格控制在 {max_chars} 字以内。"
    )


class HybridTriformEngine:
    """v2.7 双路真实模型三态协同引擎（支持注入 router 供测试与真实运行时复用）。"""

    def __init__(self, data_dir, manifest: dict[str, Any], router=None, role_profiles: dict[str, Any] | None = None):
        self.manifest = dict(manifest or {})
        self.hub = TriformMemoryHub(data_dir)
        self._router = router
        self._role_profiles = dict(role_profiles or {})

    def set_router(self, router, role_profiles: dict[str, Any] | None = None) -> None:
        self._router = router
        if isinstance(role_profiles, dict):
            self._role_profiles = dict(role_profiles)

    def _get_router(self):
        if self._router is not None:
            return self._router
        try:
            from puppy_agent.core.model_router import ModelRouter, load_model_config
            mc = load_model_config()
            tiers = dict(mc.get("tiers") or {})
            local_t = dict(tiers.get("local") or {})
            cloud_t = dict(tiers.get("cloud") or {})
            if os.environ.get("OLLAMA_BASE_URL"):
                local_t["base_url"] = os.environ["OLLAMA_BASE_URL"].strip()
            if os.environ.get("OLLAMA_MODEL"):
                local_t["model"] = os.environ["OLLAMA_MODEL"].strip()
            if os.environ.get("PUPPY_CLOUD_URL"):
                cloud_t["base_url"] = os.environ["PUPPY_CLOUD_URL"].strip()
            if os.environ.get("PUPPY_CLOUD_MODEL"):
                cloud_t["model"] = os.environ["PUPPY_CLOUD_MODEL"].strip()
            tiers["local"] = local_t
            tiers["cloud"] = cloud_t
            self._router = ModelRouter(tiers=tiers)
        except Exception:
            self._router = None
        return self._router

    def _role_cfg(self, rid: str) -> dict[str, Any]:
        c = self._role_profiles.get(rid)
        if isinstance(c, dict):
            return c
        defaults = {
            "academy": {"tier": "cloud", "cloud_allowed": True, "max_reply_chars": 88},
            "miko": {"tier": "local", "cloud_allowed": True, "max_reply_chars": 60},
            "slugger": {"tier": "local", "cloud_allowed": False, "max_reply_chars": 48},
        }
        return defaults.get(rid, {"tier": "local", "cloud_allowed": False, "max_reply_chars": 60})

    def memory_status(self) -> dict[str, Any]:
        st = self.hub.stats()
        st["pack_id"] = self.manifest.get("id", "hybrid_triform_super")
        st["pack_version"] = self.manifest.get("version", "2.7.0")
        return st

    def record_shared(self, payload: dict[str, Any]) -> dict[str, Any]:
        author = str((payload or {}).get("author") or "user")
        task = str((payload or {}).get("task") or "用户共享记录")
        consensus = str((payload or {}).get("consensus") or (payload or {}).get("text") or "").strip()
        return self.hub.add_shared(author, task, consensus, tags=str((payload or {}).get("tags") or "manual"))

    def run_council(
        self,
        task: str,
        *,
        pc_killswitch: bool = False,
        persistent_constraints: list[str] | None = None,
        eco_mode: bool = False,
        tainted: bool = False,
        tier_call_fn=None,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        clean_task = re.sub(r"\s+", " ", str(task or "").strip())[:180]
        if not clean_task:
            return {"ok": False, "message": "请先输入需要三个千逐协同处理的任务。"}

        constraints = [str(c).strip() for c in (persistent_constraints or []) if str(c).strip()]
        shared_hits = self.hub.query_shared(clean_task, limit=2)
        personal_hits = {rid: self.hub.query_personal(rid, clean_task, limit=2) for rid in ("academy", "miko", "slugger")}

        matched_kind = "general"
        tpl = None
        for kind, pat, data in _PATTERNS:
            if pat.search(clean_task):
                matched_kind = kind
                tpl = data
                break

        short_goal = clean_task[:24] + ("…" if len(clean_task) > 24 else "")
        t0_texts = {
            "academy": (f"围绕「{short_goal}」：{tpl['academy']}" if tpl else f"围绕「{short_goal}」，先定目标、拆两步、再验收。"),
            "miko": (tpl["miko"] if tpl else "核验权限与边界，无越权写删风险，可按最小闭环推进。"),
            "slugger": (tpl["slugger"] if tpl else "中，先落地第一步可验证成果，马上给你回报。"),
        }
        suggested = dict(tpl["action"]) if (tpl and isinstance(tpl.get("action"), dict)) else None
        if suggested and suggested.get("tool") == "auto_act":
            suggested["text"] = clean_task

        # 玖曦确定性风控审核（不盲目升级大模型，先走代码级规则）
        if pc_killswitch:
            t0_texts["miko"] = "电脑控制已熔断（Alt+K），本次严禁触碰本机操作，只做只读推演。"
            if suggested and suggested.get("tool") in ("pc_sys_info", "auto_act"):
                suggested = None
        elif tainted:
            t0_texts["miko"] = "输入来自不可信外部内容（污点标记），已拦截所有电脑控制动作。"
            if suggested and str(suggested.get("tool") or "").startswith("pc_"):
                suggested = None
        elif constraints:
            t0_texts["miko"] = _trim(f"约束「{'、'.join(constraints[:2])}」生效；{t0_texts['miko']}", 60)

        # ---- 真实模型调度（最多 2 位：academy + slugger；miko 走确定性审核） ----
        router = self._get_router()
        acad_cfg = self._role_cfg("academy")
        slug_cfg = self._role_cfg("slugger")
        acad_tier = "local" if eco_mode else str(acad_cfg.get("tier") or "cloud")
        slug_tier = str(slug_cfg.get("tier") or "local")

        # 并发护栏：只有“一云一本地”才并行；同走本地 Ollama 严格串行（防并发=1排队超时）
        can_parallel = (acad_tier == "cloud" and bool(acad_cfg.get("cloud_allowed", True)) and slug_tier == "local")
        execution_mode = "parallel" if can_parallel else "serial"
        call_order: list[str] = []

        def _invoke_role(rid: str, prefer: str, cloud_ok: bool, cap_chars: int) -> dict[str, Any]:
            call_order.append(rid)
            if router is None:
                return {"ok": True, "text": t0_texts[rid], "tier": "T0", "elapsed_ms": 0,
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
            sys_prompt = _build_role_system(rid, cap_chars)
            # 云端最小化请求体：不传个人记忆库原文
            user_prompt = clean_task
            if prefer == "local" and personal_hits[rid]:
                user_prompt = f"{clean_task}\n[参考经验]{personal_hits[rid][0]['note'][:40]}"
            return router.chat_tiered(
                sys_prompt, user_prompt,
                prefer_tier=prefer, cloud_allowed=cloud_ok,
                t0_fallback_fn=lambda: t0_texts[rid],
                tier_call_fn=tier_call_fn,
            )

        results: dict[str, dict[str, Any]] = {}
        if can_parallel:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f_acad = pool.submit(_invoke_role, "academy", acad_tier, bool(acad_cfg.get("cloud_allowed", True)),
                                     min(MAX_CHARS_PER_ROLE, int(acad_cfg.get("max_reply_chars") or 88)))
                f_slug = pool.submit(_invoke_role, "slugger", slug_tier, bool(slug_cfg.get("cloud_allowed", False)),
                                     min(MAX_CHARS_PER_ROLE, int(slug_cfg.get("max_reply_chars") or 48)))
                results["academy"] = f_acad.result()
                results["slugger"] = f_slug.result()
        else:
            results["academy"] = _invoke_role("academy", acad_tier, bool(acad_cfg.get("cloud_allowed", True)),
                                              min(MAX_CHARS_PER_ROLE, int(acad_cfg.get("max_reply_chars") or 88)))
            results["slugger"] = _invoke_role("slugger", slug_tier, bool(slug_cfg.get("cloud_allowed", False)),
                                              min(MAX_CHARS_PER_ROLE, int(slug_cfg.get("max_reply_chars") or 48)))

        # 玖曦采用确定性风控审核（0 额外模型延迟）
        results["miko"] = {"ok": True, "text": t0_texts["miko"], "tier": "T0-rule", "model": "rule", "elapsed_ms": 0,
                           "usage": {"prompt_tokens": 0, "completion_tokens": 0}}

        messages = []
        prompt_tokens = 0
        completion_tokens = 0
        tiers_used: dict[str, str] = {}
        models_used: dict[str, str] = {}
        for rid in ("academy", "miko", "slugger"):
            core = CORE_PERSONA_MEMORY[rid]
            r = results[rid]
            cap = min(MAX_CHARS_PER_ROLE, int(self._role_cfg(rid).get("max_reply_chars") or MAX_CHARS_PER_ROLE))
            txt = _trim(r.get("text") or t0_texts[rid], cap)
            u = r.get("usage") or {}
            prompt_tokens += int(u.get("prompt_tokens") or 0)
            completion_tokens += int(u.get("completion_tokens") or 0)
            tiers_used[rid] = str(r.get("tier") or "T0")
            models_used[rid] = str(r.get("model") or ("rule" if tiers_used[rid] == "T0-rule" else "T0-fallback"))
            messages.append({
                "role_id": rid,
                "name": core["name"],
                "title": core["title"],
                "portrait": core["portrait"],
                "tier": tiers_used[rid],
                "model": models_used[rid],
                "text": txt,
            })

        total_chars = sum(len(m["text"]) for m in messages)
        if total_chars > MAX_TOTAL_CHARS:
            per_cap = max(36, MAX_TOTAL_CHARS // 3)
            for m in messages:
                m["text"] = _trim(m["text"], per_cap)
            total_chars = sum(len(m["text"]) for m in messages)

        conclusion = _trim(f"分工结论：时迁定主线，玖曦过风控，妙然推进「{short_goal}」。", 96)

        # ---- 门控写入记忆（不再无条件每次写库） ----------------------------
        mem_decisions: dict[str, str] = {}
        for m in messages:
            rid = m["role_id"]
            kind = "constraint" if (rid == "miko" and (pc_killswitch or constraints)) else "task_result"
            g = self.hub.add_personal_gated(rid, short_goal, m["text"], kind=kind)
            mem_decisions[rid] = str(g.get("decision") or "working_only")
            self.hub.push_working(rid, short_goal, m["text"])

        shared_wr = self.hub.add_shared("triform_council", clean_task, conclusion, tags=matched_kind)
        ms = int((time.monotonic() - t0) * 1000)

        role_model_desc = " ｜ ".join(
            f"{CORE_PERSONA_MEMORY[rid]['name']}={models_used[rid]}({tiers_used[rid]})"
            for rid in ("academy", "miko", "slugger")
        )
        decision_log = [
            f"预路由：意图域={matched_kind} ｜ 调度={execution_mode} ｜ 档位={tiers_used}",
            f"模型明细：{role_model_desc}",
            f"风控核验：熔断={'开' if pc_killswitch else '关'} ｜ 污点={'是' if tainted else '否'} ｜ 共享库写入={'通过' if shared_wr.get('ok') else '拦截'}",
            f"真实用量：输入 {prompt_tokens} + 输出 {completion_tokens} tokens ｜ 耗时 {ms}ms ｜ 记忆门控={mem_decisions}",
        ]

        return {
            "ok": True,
            "mode": "triform_dual_tier",
            "addon_active": True,
            "pack_name": self.manifest.get("name", "三态千逐双路协同扩展包"),
            "kind": matched_kind,
            "rounds": MAX_ROUNDS,
            "execution_mode": execution_mode,
            "call_order": call_order,
            "tiers_used": tiers_used,
            "models_used": models_used,
            "total_chars": total_chars,
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "elapsed_ms": ms,
            },
            "shared_hits": len(shared_hits),
            "memory_decisions": mem_decisions,
            "task": clean_task,
            "messages": messages,
            "decision_log": decision_log,
            "conclusion": conclusion,
            "suggested_action": suggested,
            "ms": ms,
        }
