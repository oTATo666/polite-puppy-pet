# -*- coding: utf-8 -*-
"""礼帽小狗 · 多步执行器（AG-4 / Agent 2.0）
=============================================

把「规划 → 执行 → 观察 → 再规划」收进一个有预算、有防循环、有污点追踪
的循环里。**安全语义不变**：每一步仍走 runtime.call（风险分级 / 确认令牌 /
沙盒 / 审计一个不少），执行器只负责调度。

防线（对应审阅「自主循环的风险」）：
  · 预算：max_steps（默认 5 步）+ 时间预算（默认 30s），超了即停；
  · 防循环：同一步骤指纹（tool + 排序后的 args）第二次出现 → 取消剩余；
  · 拒绝即停：任何一步被安全层硬拒（denied）→ 取消剩余步骤；
  · 确认挂起：某步 need_confirm 且没有令牌 → 计划挂起（可 resume 续跑），
    不丢上下文；
  · 污点追踪：只要读过外部数据（untrusted），后续所有步骤与最终输出都标
    tainted=True——提示词层据此降低对结果的信任；
  · 观察压缩：工具结果只留一句人话进下一步规划，不把原文喂回去
    （文件内容不进提示词——与 AG-3 的请求体最小化同一条线）。

接口：
    Executor(runtime, planner).run(text) -> dict
    Executor.resume(plan_id, confirm_token) -> dict   # 挂起计划续跑
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

DEFAULT_MAX_STEPS = 3      # 方案§6：默认最多 3 步（配置可调到 5）
DEFAULT_BUDGET_MS = 20_000  # 方案§6：总时长 20 秒


def _fingerprint(tool: str, args: dict) -> str:
    try:
        canon = json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        canon = str(args)
    return "%s|%s" % (tool, canon)



# ---- v2.0 安全与可靠增强（arXiv 2605.07110 持久约束挂载 + Dream-RSI 预检 + Skill-V 契约） ----
_READONLY_CONSTRAINTS = ("只读不改", "只起草不发送", "只看不改", "readonly")
_NO_DELETE_CONSTRAINTS = ("禁止删除", "不许删除", "严禁删除")
_NO_NET_CONSTRAINTS = ("严禁外发", "禁止外发", "禁止联网", "不外发")


def _normalize_constraints(constraints: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    if not constraints:
        return out
    for c in constraints:
        s = str(c or "").strip()
        if s and s not in out:
            out.append(s[:48])
    return out


def _check_skill_contract(spec, args: dict) -> tuple[bool, str]:
    """Skill-V 轻量入参契约校验：检查必填参数是否齐备，零副作用。"""
    if spec is None:
        return True, ""
    params = getattr(spec, "parameters", None) or getattr(spec, "params", None)
    if not isinstance(params, dict):
        return True, ""
    req = params.get("required") if isinstance(params.get("required"), list) else []
    missing = [k for k in req if k not in (args or {}) or (args or {}).get(k) in (None, "")]
    if missing:
        return False, "缺少必要参数：%s" % "、".join(str(x) for x in missing)
    return True, ""


def _check_persistent_constraints(tool: str, spec, args: dict,
                                  constraints: list[str]) -> tuple[bool, str]:
    """arXiv 2605.07110 持久约束守卫：每一步执行前强制核验约束，防长链路漂移。"""
    if not constraints or spec is None:
        return True, ""
    risk_val = str(getattr(getattr(spec, "risk", None), "value", "read") or "read").lower()
    tags = set(str(t).lower() for t in (getattr(spec, "tags", None) or []))
    perms = set(str(p).lower() for p in (getattr(spec, "permissions", None) or []))
    tl = str(tool or "").lower()

    for c in constraints:
        cl = c.lower()
        if any(k in cl for k in _READONLY_CONSTRAINTS):
            if risk_val != "read" or ("pc_action" in tags) or ("write" in tags):
                return False, "受持久约束「%s」限制，已阻止写/操类工具 %s" % (c, tool)
        if any(k in cl for k in _NO_DELETE_CONSTRAINTS):
            if any(w in tl for w in ("delete", "remove", "rm", "trash", "del")):
                return False, "受持久约束「%s」限制，已阻止删除类工具 %s" % (c, tool)
        if any(k in cl for k in _NO_NET_CONSTRAINTS):
            if "net" in perms or "network" in tags or any(w in tl for w in ("send", "mail", "upload", "http")):
                return False, "受持久约束「%s」限制，已阻止外发/联网工具 %s" % (c, tool)
    return True, ""


def _build_dry_run_preview(tool: str, spec, args: dict,
                           constraints: list[str], contract_ok: bool) -> dict:
    """Dream-RSI 轻量 Dry-run 预检摘要（零副作用，供审计与确认卡展示）。"""
    risk_val = str(getattr(getattr(spec, "risk", None), "value", "read") or "read") if spec else "unknown"
    impact = "high" if risk_val in ("high", "confirm", "danger") else ("medium" if risk_val == "write" else "low")
    return {
        "tool": tool,
        "risk": risk_val,
        "impact_level": impact,
        "contract_ok": bool(contract_ok),
        "constraints_checked": list(constraints),
    }


class Executor:
    """多步执行器。planner 是任何带 plan(text)->dict 的对象。"""

    name = "executor"

    def __init__(self, runtime, planner,
                 max_steps: int = DEFAULT_MAX_STEPS,
                 budget_ms: int = DEFAULT_BUDGET_MS):
        self.rt = runtime
        self.planner = planner
        self.max_steps = max(1, int(max_steps))
        self.budget_ms = int(budget_ms)
        # 挂起中的计划（等确认令牌）：plan_id → 状态
        self.pending: dict[str, dict] = {}

    # ---- 观察压缩 ----------------------------------------------------------
    @staticmethod
    def compress(tool: str, res: dict) -> str:
        """把工具结果压成一句人话。原文不进下一步（防注入扩散）。"""
        if not isinstance(res, dict):
            return "工具返回格式不对"
        if not res.get("ok"):
            return "失败了：%s" % (res.get("message") or "原因不明")
        # R6-A：插件提供的无隐私一句话摘要（如电脑内存、截图文件名、剪贴板字数）
        brief = res.get("brief")
        if isinstance(brief, str) and brief.strip():
            return brief.strip()
        # 只留事实：ok / 计数 / 名称。content 一律不回带。
        bits = []
        if res.get("count") is not None:
            bits.append("%s 项" % res.get("count"))
        if res.get("path"):
            p = str(res["path"])
            bits.append(p.split("\\")[-1].split("/")[-1])
        if res.get("stats") and isinstance(res["stats"], dict):
            bits.append("统计完成")
        return ("成功：" + "，".join(bits)) if bits else "成功"

    # ---- 单步 ---------------------------------------------------------------
    def _exec_step(self, plan: dict, state: dict, confirm_token: str = "") -> dict:
        """执行一步。返回步骤记录；并更新 state（tainted / seen 指纹）。"""
        tool = str(plan.get("tool") or "")
        args = plan.get("args") or {}
        fp = _fingerprint(tool, args)

        step = {"tool": tool, "args": args, "ok": False, "summary": "",
                "tainted": bool(state.get("tainted")), "ms": 0,
                "need_confirm": False, "confirm_token": "", "denied": False}

        if not tool:
            step["summary"] = "规划为空（闲聊）"
            step["done"] = True
            return step

        if fp in state["seen"]:
            step["summary"] = "重复步骤（防循环），取消剩余"
            step["loop"] = True
            step["cancel_rest"] = True
            return step

        # R6-A 污点强制：本链已读过外部不可信数据（如剪贴板）时，
        # 禁止自动驱动 pc_action 类电脑操作；既有 fs_*/mem_*/assistant 行为不变。
        spec = self.rt.registry.get(tool)
        if state.get("tainted") and spec is not None and "pc_action" in (spec.tags or []):
            step["denied"] = True
            step["summary"] = "前面读到的外部内容不能直接驱动电脑操作，请你直接告诉我要做什么"
            state["seen"].add(fp)
            return step

        # v2.0 持久约束核验 + Skill-V 契约预检 + Dream-RSI Dry-run 摘要
        active_constraints = list(state.get("constraints") or [])
        c_ok, c_msg = _check_persistent_constraints(tool, spec, args, active_constraints)
        contract_ok, _ = _check_skill_contract(spec, args)
        if active_constraints or (spec is not None and str(getattr(getattr(spec, "risk", None), "value", "read")) != "read"):
            step["dry_run"] = _build_dry_run_preview(tool, spec, args, active_constraints, contract_ok)
        if not c_ok:
            step["denied"] = True
            step["summary"] = c_msg
            step["constraint_blocked"] = True
            state["seen"].add(fp)
            return step

        t0 = time.monotonic()
        # v2.7 能力令牌与污点守卫：仅允许本次授权工具集，且污点内容禁止触发 pc_*
        cap_set = state.get("allowed_tools")
        if cap_set is not None and tool not in cap_set:
            return {"tool": tool, "args": args, "ok": False, "denied": True,
                    "summary": f"能力令牌未授权调用工具 {tool}", "ms": 0,
                    "tainted": bool(state.get("tainted"))}
        if state.get("tainted") and str(tool).startswith("pc_"):
            return {"tool": tool, "args": args, "ok": False, "denied": True,
                    "summary": f"污点上下文禁止触发电脑控制工具 {tool}", "ms": 0,
                    "tainted": True}
        res = self.rt.call(tool, args, confirm_token)
        step["ms"] = int((time.monotonic() - t0) * 1000)
        if not isinstance(res, dict):
            res = {"ok": False, "message": "工具返回格式不对"}

        step["ok"] = bool(res.get("ok"))
        step["summary"] = self.compress(tool, res)
        if res.get("need_confirm"):
            step["need_confirm"] = True
            step["confirm_token"] = str(res.get("confirm_token") or "")
        if res.get("denied"):
            step["denied"] = True
        if res.get("risk"):
            step["risk"] = str(res.get("risk"))
        if isinstance(res.get("display"), str) and res.get("display"):
            step["display"] = res.get("display")
        if res.get("snapshot_id"):
            step["snapshot_id"] = res.get("snapshot_id")
        if res.get("untrusted"):
            state["tainted"] = True   # 读了外部数据 → 后续全带污点
        step["tainted"] = bool(state.get("tainted"))

        state["seen"].add(fp)
        return step

    # ---- 多步 ---------------------------------------------------------------
    def run(self, text: str, confirm_token: str = "", constraints: list[str] | None = None,
            allowed_tools: set[str] | frozenset[str] | None = None) -> dict:
        text = str(text or "")
        # 方案§5：通知规划器新回合开始（ModelPlanner 据此重置云端调用计数）
        try:
            begin = getattr(self.planner, "begin_turn", None)
            if callable(begin):
                begin()
        except Exception:
            pass
        plan_id = uuid.uuid4().hex[:12]
        state = {"seen": set(), "tainted": False, "constraints": _normalize_constraints(constraints),
                 "allowed_tools": set(allowed_tools) if allowed_tools is not None else None}
        steps: list = []
        t0 = time.monotonic()
        cancelled = False
        pending_step: dict | None = None
        resume_text = text

        for i in range(self.max_steps):
            if (time.monotonic() - t0) * 1000 > self.budget_ms:
                cancelled = True
                break
            plan = self.planner.plan(resume_text)
            tool = str(plan.get("tool") or "")
            if not tool and steps:
                # 链中间规划为空（没下一步了）→ 直接结束，不记"闲聊"步骤
                #（只有第一步的空规划才算步骤，那是"这句话不需要动手"）
                break
            step = self._exec_step(plan, state, confirm_token if i == 0 else "")
            step["step"] = i + 1
            steps.append(step)

            if step.get("cancel_rest"):
                cancelled = True
                break
            if step.get("denied"):
                cancelled = True   # 硬拒 → 取消剩余
                break
            if step.get("need_confirm") and not confirm_token:
                pending_step = step     # 挂起等令牌
                break
            if not step["ok"] or not tool:
                break              # 失败/闲聊 → 停
            # 成功一步后：把观察喂给规划器决定要不要继续
            resume_text = "（上一步：%s %s → %s）%s" % (
                tool, "、".join(str(k) for k in (step.get("args") or {})),
                step["summary"], text)

        out = {"ok": all(s.get("ok") for s in steps) if steps else True,
               "plan_id": plan_id, "steps": steps,
               "steps_total": len(steps),
               "cancelled": cancelled,
               "tainted": bool(state.get("tainted")),
               "elapsed_ms": int((time.monotonic() - t0) * 1000),
               "constraints": list(state.get("constraints") or []),
               "planner": getattr(self.planner, "name", "?")}

        if pending_step is not None:
            out["pending"] = True
            out["need_confirm"] = True
            out["confirm_token"] = pending_step.get("confirm_token") or ""
            out["pending_tool"] = pending_step.get("tool") or ""
            out["pending_args"] = pending_step.get("args") or {}
            out["resume_text"] = resume_text
            # 存挂起状态供 /api/agent/resume。挂起步的指纹要从 seen 里摘掉——
            # 那一步还没真正执行（在等令牌），不摘的话 resume 会被防循环误杀
            fp = _fingerprint(pending_step.get("tool") or "",
                              pending_step.get("args") or {})
            state["seen"].discard(fp)
            self.pending[plan_id] = {"state": state, "steps": steps,
                                     "resume_text": resume_text,
                                     "ts": time.time(),
                                     "tool": pending_step.get("tool") or "",
                                     "args": pending_step.get("args") or {}}
        return out

    # ---- 续跑 ---------------------------------------------------------------
    def resume(self, plan_id: str, confirm_token: str) -> dict:
        pend = self.pending.pop(str(plan_id or ""), None)
        if pend is None:
            return {"ok": False, "message": "没有挂起的计划：%s" % plan_id}
        if time.time() - float(pend.get("ts") or 0) > 600:
            return {"ok": False, "message": "挂起计划已过期（10 分钟）"}

        tool = pend["tool"]
        args = pend["args"]
        state = pend["state"]
        steps = list(pend["steps"])
        resume_text = pend["resume_text"]
        t0 = time.monotonic()
        cancelled = False

        # 先补执行挂起的那步
        step = self._exec_step({"tool": tool, "args": args}, state,
                               confirm_token)
        step["step"] = len(steps) + 1
        steps.append(step)
        # 补执行成功 → 历史上那条"等待确认"的记录（ok=False）翻成成功，
        # 否则整链 ok 会被它拉低
        if step.get("ok"):
            for prev in steps:
                if prev is not step and prev.get("need_confirm") and \
                        prev.get("tool") == tool:
                    prev["ok"] = True
                    prev["resumed_ok"] = True
        if step.get("cancel_rest") or step.get("denied"):
            cancelled = True
        if step["ok"] and not step.get("need_confirm"):
            resume_text = "（上一步：%s → %s）%s" % (
                tool, step["summary"], resume_text)
            # 继续剩余预算
            used = len(steps)
            for i in range(used, self.max_steps):
                if (time.monotonic() - t0) * 1000 > self.budget_ms:
                    cancelled = True
                    break
                plan = self.planner.plan(resume_text)
                if not str(plan.get("tool") or ""):
                    break            # 没下一步了，不记闲聊步骤
                st = self._exec_step(plan, state)
                st["step"] = i + 1
                steps.append(st)
                if st.get("cancel_rest") or st.get("denied"):
                    cancelled = True
                    break
                if not st["ok"] or not st.get("tool"):
                    break
                resume_text = "（上一步：%s → %s）%s" % (
                    st.get("tool"), st["summary"], resume_text)

        return {"ok": all(s.get("ok") for s in steps) if steps else True,
                "plan_id": plan_id, "resumed": True, "steps": steps,
                "steps_total": len(steps), "cancelled": cancelled,
                "tainted": bool(state.get("tainted")),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "constraints": list(state.get("constraints") or []),
               "planner": getattr(self.planner, "name", "?")}
