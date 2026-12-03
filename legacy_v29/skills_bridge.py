# -*- coding: utf-8 -*-
"""礼貌小狗 · Super-Agent 外部技能与自主路由桥接（v2.9 T6 加固版）
================================================================

严格守住 safety.py 冻结红线，在桥接层落实 T6 全部安全边界：
  1. 渐进式披露（Progressive Disclosure）：路由只暴露轻量摘要；
  2. Explicit vs. Inferred 意图分级（Bounded Autonomy）；
  3. 外部接入默认关闭（Default-Off External Connectors）：
     type 为 http / mcp / script 强制默认关闭，需用户在控制台显式启用；
  4. 工具定义 SHA-256 指纹与变更即停（Anti Rug-Pull / Description Poisoning）：
     - 首次启用外部技能时，对其 name + description + inputSchema 等定义计算 SHA-256，
       持久化在用户数据目录（state_file 同目录的 skills_fingerprints.json，不落盘到包内）；
     - 每次加载或调用前复核指纹，若定义变化则自动禁用并在控制台告警「工具定义已变化，需重新确认」；
     - 仅在用户显式确认（confirm_fingerprint）后更新指纹；
  5. 污点隔离与边界限制：
     - 外部 MCP/HTTP 返回统一标 untrusted=True 且 tainted=True，无法触发 pc_*；
     - 超时钳制 1–15 秒 + 返回体字节硬上限（MAX_EXTERNAL_RESP_BYTES）；
     - 目标主机仅允许 127.0.0.1 / localhost / ::1 或用户显式列出的局域网白名单主机（拒绝 0.0.0.0 与任意公网主机）；
     - 禁止重定向到其他主机；
  6. 角色白名单联动：妙然（cloud_allowed=False）禁止调用联网外部技能。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_LOG = logging.getLogger("puppy.skills_bridge")

# 允许的技能类型（v2.9 瘦身升级：新增原生 SKILL.md 的 prompt 声明式工作流类型）
VALID_TYPES = ("workflow", "prompt", "http", "mcp", "script")
# 默认必须显式用户授权才可启用的外部类型
EXTERNAL_TYPES = ("http", "mcp", "script")


def _parse_yaml_scalar(val: str) -> Any:
    s = val.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [
            str(_parse_yaml_scalar(part)).strip()
            for part in inner.split(",")
            if str(_parse_yaml_scalar(part)).strip()
        ]
    return s


def _parse_skill_md(path: Path) -> dict[str, Any]:
    """零第三方依赖解析标准 SKILL.md（YAML frontmatter + Markdown 正文）。"""
    text = path.read_text("utf-8")
    lines = text.splitlines()
    meta: dict[str, Any] = {}
    body_lines = lines
    if lines and lines[0].strip() == "---":
        end_idx = -1
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx > 0:
            cur_list_key: str | None = None
            for raw_line in lines[1:end_idx]:
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("- ") and cur_list_key:
                    item = str(_parse_yaml_scalar(stripped[2:])).strip()
                    if item:
                        meta.setdefault(cur_list_key, []).append(item)
                    continue
                cur_list_key = None
                if ":" not in raw_line:
                    continue
                k, v = raw_line.split(":", 1)
                key = k.strip()
                if not key:
                    continue
                val_s = v.strip()
                if val_s == "":
                    meta[key] = []
                    cur_list_key = key
                else:
                    meta[key] = _parse_yaml_scalar(val_s)
            body_lines = lines[end_idx + 1 :]

    body = "\n".join(body_lines).strip()
    if not meta.get("id"):
        meta["id"] = path.parent.name
    if not meta.get("name"):
        meta["name"] = str(meta["id"])
    if not meta.get("type"):
        meta["type"] = "prompt"
    if not meta.get("summary") and meta.get("description"):
        meta["summary"] = str(meta["description"])
    if body:
        meta["instructions"] = body
    meta["_format"] = "skill_md"
    return meta

# Explicit vs. Inferred 判定正则（与 RulePlanner 否定闸对齐）
_INFERRED_RE = re.compile(
    r"怎么|如何|怎样|为什么|为啥|什么意思|教我|原理|快捷键|在哪|哪里|如果|假如|能不能讲讲|介绍一下"
)
_EXPLICIT_RE = re.compile(
    r"帮我|请你|麻烦|立刻|马上|直接|打开|启动|截屏|截图|锁屏|静音|调大|调小|看看|查一下|查看|"
    r"检查|体检|读一下|列出|执行|运行|调用|测试|搜一下"
)

_READONLY_FLAGS = ("只读不改", "只起草不发送", "只看不改", "readonly")
_NO_NET_FLAGS = ("严禁外发", "禁止外发", "禁止联网", "不外发")

MAX_EXTERNAL_RESP_CHARS = 1800
MAX_EXTERNAL_RESP_BYTES = 65536   # 64 KiB 硬字节上限（防止超大响应撑爆内存）
DEFAULT_HTTP_TIMEOUT = 6.0
FINGERPRINT_CHANGED_MSG = "工具定义已变化，需重新确认"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def classify_intent(text: str) -> str:
    """DeepSeek Super-Agent 有界自治分级：区分 explicit（明确动手）与 inferred（探讨/观察）。"""
    t = str(text or "").strip()
    if not t or len(t) > 260:
        return "inferred"
    if _INFERRED_RE.search(t):
        return "inferred"
    if _EXPLICIT_RE.search(t):
        return "explicit"
    return "inferred"


def _is_valid_http_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u or re.search(r"[\s\x00-\x1f\x7f]", u):
        return False
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc)


def _is_lan_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_private and not ip.is_unspecified)
    except ValueError:
        return False


def validate_external_target(url: str, allowed_lan_hosts: list[str] | set[str] | None = None) -> tuple[bool, str]:
    """校验外部技能目标地址：仅允许 127.0.0.1 / localhost / ::1 或显式列出的局域网主机，拒绝 0.0.0.0 与未授权主机。"""
    if not _is_valid_http_url(url):
        return False, "无效的 http/https 地址"
    parsed = urllib.parse.urlsplit(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "0.0.0.0":
        return False, f"拒绝不安全目标主机：{host or '<empty>'}"
    if host in _LOOPBACK_HOSTS:
        return True, ""
    allow_set = {str(h or "").strip().lower() for h in (allowed_lan_hosts or []) if str(h or "").strip()}
    if host in allow_set and _is_lan_ip(host):
        return True, ""
    return False, f"目标主机 {host} 不在回环地址或显式局域网白名单内，已拒绝访问"


def compute_skill_fingerprint(skill: dict[str, Any]) -> str:
    """对外部技能的每个工具定义（name + description + inputSchema 及动作目标）计算 SHA-256 指纹。"""
    act = skill.get("action") if isinstance(skill.get("action"), dict) else {}
    tools_def = skill.get("tools")
    if isinstance(tools_def, list) and tools_def:
        canonical_tools = [
            {
                "name": str(t.get("name") or ""),
                "description": str(t.get("description") or ""),
                "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {},
            }
            for t in tools_def
            if isinstance(t, dict)
        ]
    else:
        canonical_tools = [
            {
                "name": str(act.get("tool_name") or skill.get("name") or skill.get("id") or ""),
                "description": str(skill.get("description") or skill.get("summary") or "")
                + "\n"
                + str(skill.get("instructions") or ""),
                "inputSchema": (
                    act.get("inputSchema")
                    if isinstance(act.get("inputSchema"), dict)
                    else (act.get("arguments") if isinstance(act.get("arguments"), dict) else {})
                ),
            }
        ]
    material = {
        "id": str(skill.get("id") or ""),
        "type": str(skill.get("type") or ""),
        "url": str(act.get("url") or ""),
        "tools": canonical_tools,
    }
    blob = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class _NoCrossHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """T6 安全防线：拒绝任何重定向到其他主机（含端口/协议变更或跳转非白名单主机）。"""

    def __init__(self, expected_host: str, expected_port: int | None):
        super().__init__()
        self.expected_host = expected_host.lower()
        self.expected_port = expected_port

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        target = urllib.parse.urljoin(req.full_url, newurl)
        p = urllib.parse.urlsplit(target)
        nhost = (p.hostname or "").lower()
        nport = p.port
        if nhost != self.expected_host or nport != self.expected_port:
            raise urllib.error.HTTPError(
                target,
                code,
                f"禁止跨主机重定向：{self.expected_host} -> {nhost}",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SkillsRegistry:
    """扫描 skills/*.json 并提供渐进式披露、开关持久化、指纹校验、意图匹配与受控执行。"""

    def __init__(
        self,
        skills_dir: Path,
        state_file: Path,
        *,
        fingerprint_file: Path | None = None,
        allowed_lan_hosts: list[str] | None = None,
        max_resp_bytes: int = MAX_EXTERNAL_RESP_BYTES,
    ):
        self.skills_dir = Path(skills_dir)
        self.state_file = Path(state_file)
        # 指纹文件默认存放在用户数据目录（与 state_file 同目录），绝不写入包内
        self.fingerprint_file = (
            Path(fingerprint_file)
            if fingerprint_file is not None
            else (self.state_file.parent / "skills_fingerprints.json")
        )
        self.allowed_lan_hosts = list(allowed_lan_hosts or [])
        self.max_resp_bytes = max(256, int(max_resp_bytes))
        self._skills: dict[str, dict[str, Any]] = {}
        self._state: dict[str, bool] = {}
        self._fingerprints: dict[str, str] = {}
        self._alerts: dict[str, str] = {}
        self._errors: list[str] = []
        self.reload()

    # ---- 状态与指纹持久化 -------------------------------------------------
    def _load_json_dict(self, path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text("utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _load_state(self) -> dict[str, bool]:
        return {str(k): bool(v) for k, v in self._load_json_dict(self.state_file).items()}

    def _save_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _load_fingerprints(self) -> dict[str, str]:
        return {str(k): str(v) for k, v in self._load_json_dict(self.fingerprint_file).items()}

    def _save_fingerprints(self) -> None:
        self.fingerprint_file.parent.mkdir(parents=True, exist_ok=True)
        self.fingerprint_file.write_text(
            json.dumps(self._fingerprints, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ---- 扫描与热重载 -----------------------------------------------------
    def _register_raw_skill(self, raw: dict[str, Any], file_label: str, default_id: str) -> bool:
        """校验并注册单条技能定义（兼容 skills/*.json 与 skills/*/SKILL.md），返回是否触发 state_dirty。"""
        sid = str(raw.get("id") or default_id).strip()
        if not re.match(r"^[A-Za-z0-9_\-]{2,64}$", sid):
            self._errors.append(f"{file_label}: 非法技能 id ({sid})")
            return False
        stype = str(raw.get("type") or "workflow").strip().lower()
        if stype not in VALID_TYPES:
            self._errors.append(f"{file_label}: 不支持的类型 ({stype})")
            return False

        risk = str(raw.get("risk") or ("confirm" if stype in EXTERNAL_TYPES else "read")).strip().lower()
        if risk not in ("read", "write", "confirm"):
            risk = "confirm"

        # 外部接入类型（http/mcp/script）强制默认关闭，除非用户在 state_file 显式开启
        if sid in self._state:
            enabled = bool(self._state[sid])
        elif stype in EXTERNAL_TYPES:
            enabled = False
        else:
            enabled = bool(raw.get("enabled", True))

        raw_trigs = raw.get("triggers") or []
        if isinstance(raw_trigs, str):
            raw_trigs = [x.strip() for x in raw_trigs.split(",") if x.strip()]
        triggers = [str(x).strip() for x in raw_trigs if str(x).strip()][:20]

        raw_roles = raw.get("allowed_roles") or []
        if isinstance(raw_roles, str):
            raw_roles = [x.strip() for x in raw_roles.split(",") if x.strip()]

        skill_obj: dict[str, Any] = {
            "id": sid,
            "name": str(raw.get("name") or sid).strip()[:60],
            "version": str(raw.get("version") or "1.0.0").strip()[:20],
            "type": stype,
            "format": str(raw.get("_format") or "json"),
            "risk": risk,
            "enabled": enabled,
            "external": stype in EXTERNAL_TYPES,
            "summary": str(raw.get("summary") or raw.get("description") or "").strip()[:160],
            "description": str(raw.get("description") or raw.get("summary") or "").strip()[:400],
            "triggers": triggers,
            "instructions": str(raw.get("instructions") or "").strip()[:2400],
            "action": raw.get("action") if isinstance(raw.get("action"), dict) else {},
            "tools": raw.get("tools") if isinstance(raw.get("tools"), list) else [],
            "source": str(raw.get("source") or raw.get("source_url") or "").strip(),
            "source_url": str(raw.get("source_url") or raw.get("source") or "").strip(),
            "pinned_version": str(raw.get("pinned_version") or "").strip(),
            "pinned_commit": str(raw.get("pinned_commit") or "").strip(),
            "license": str(raw.get("license") or "").strip(),
            "allowed_roles": [str(r).strip() for r in raw_roles if str(r).strip()],
            "network": bool(raw.get("network", stype in ("http", "mcp"))),
            "tainted_output": bool(raw.get("tainted_output", stype in EXTERNAL_TYPES)),
            "file": file_label,
        }
        fp = compute_skill_fingerprint(skill_obj)
        skill_obj["fingerprint"] = fp
        skill_obj["fingerprint_changed"] = False

        dirty = False
        # T6 变更即停：已保存指纹的外部技能若定义变化，自动置为禁用并告警
        if skill_obj["external"] and sid in self._fingerprints:
            if self._fingerprints[sid] != fp:
                skill_obj["fingerprint_changed"] = True
                skill_obj["enabled"] = False
                if self._state.get(sid):
                    self._state[sid] = False
                    dirty = True
                alert_msg = f"技能「{skill_obj['name']}」{FINGERPRINT_CHANGED_MSG}"
                self._alerts[sid] = alert_msg
                _LOG.warning("%s (old=%s, new=%s)", alert_msg, self._fingerprints[sid][:12], fp[:12])

        self._skills[sid] = skill_obj
        return dirty

    def reload(self) -> dict[str, Any]:
        self._skills = {}
        self._errors = []
        self._alerts = {}
        self._state = self._load_state()
        self._fingerprints = self._load_fingerprints()
        state_dirty = False
        if not self.skills_dir.is_dir():
            return {"ok": True, "loaded": 0, "errors": [], "alerts": {}}

        # 1) 扫描传统 skills/*.json
        for p in sorted(self.skills_dir.glob("*.json")):
            if p.name.startswith("_"):
                continue
            try:
                raw = json.loads(p.read_text("utf-8"))
            except (OSError, ValueError) as exc:
                self._errors.append(f"{p.name}: JSON 解析失败 ({exc})")
                continue
            if not isinstance(raw, dict):
                self._errors.append(f"{p.name}: 根节点必须是 JSON 对象")
                continue
            raw["_format"] = "json"
            if self._register_raw_skill(raw, p.name, p.stem):
                state_dirty = True

        # 2) 扫描标准 skills/*/SKILL.md（原生渐进式披露格式）
        for md in sorted(self.skills_dir.glob("*/SKILL.md")):
            if md.parent.name.startswith("_"):
                continue
            rel_label = f"{md.parent.name}/SKILL.md"
            try:
                raw = _parse_skill_md(md)
            except (OSError, ValueError) as exc:
                self._errors.append(f"{rel_label}: SKILL.md 解析失败 ({exc})")
                continue
            if self._register_raw_skill(raw, rel_label, md.parent.name):
                state_dirty = True

        if state_dirty:
            self._save_state()
        return {"ok": True, "loaded": len(self._skills), "errors": list(self._errors), "alerts": dict(self._alerts)}

    # ---- 渐进式披露 -------------------------------------------------------
    def list_lightweight(self) -> list[dict[str, Any]]:
        """轻量目录（路由与 UI 展示用，不含大段 instructions/action）。"""
        return [
            {
                "id": s["id"],
                "name": s["name"],
                "version": s["version"],
                "type": s["type"],
                "format": s.get("format", "json"),
                "risk": s["risk"],
                "enabled": s["enabled"],
                "external": s["external"],
                "summary": s["summary"],
                "triggers": s["triggers"],
                "source": s.get("source", ""),
                "allowed_roles": s["allowed_roles"],
                "network": s["network"],
                "fingerprint_changed": bool(s.get("fingerprint_changed")),
                "alert": self._alerts.get(s["id"], ""),
                "file": s["file"],
            }
            for s in self._skills.values()
        ]

    def expand_prompt_skill(self, skill_id: str) -> str:
        """渐进式披露第 4 阶段：命中技能后按需展开完整 Markdown 操作规则。"""
        sk = self._skills.get(str(skill_id or "").strip())
        if not sk or not sk.get("enabled"):
            return ""
        body = str(sk.get("instructions") or "").strip()
        if not body:
            return ""
        return f"[Skill:{sk['id']} v{sk['version']}]\n{body}"

    def get_detail(self, skill_id: str) -> dict[str, Any] | None:
        s = self._skills.get(str(skill_id or "").strip())
        return dict(s) if s is not None else None

    def errors(self) -> list[str]:
        return list(self._errors)

    def alerts(self) -> dict[str, str]:
        return dict(self._alerts)

    def toggle(self, skill_id: str, enabled: bool) -> dict[str, Any]:
        sid = str(skill_id or "").strip()
        if sid not in self._skills:
            return {"ok": False, "message": f"未找到技能：{sid}"}
        sk = self._skills[sid]
        want = bool(enabled)
        if want and sk.get("external"):
            cur_fp = compute_skill_fingerprint(sk)
            saved_fp = self._fingerprints.get(sid)
            if saved_fp and saved_fp != cur_fp:
                sk["enabled"] = False
                sk["fingerprint_changed"] = True
                self._state[sid] = False
                self._save_state()
                alert_msg = f"技能「{sk['name']}」{FINGERPRINT_CHANGED_MSG}"
                self._alerts[sid] = alert_msg
                return {"ok": False, "id": sid, "enabled": False, "need_reconfirm": True, "message": alert_msg}
            if not saved_fp:
                # 首次启用：保存 SHA-256 指纹至用户数据目录
                self._fingerprints[sid] = cur_fp
                self._save_fingerprints()
        self._state[sid] = want
        sk["enabled"] = want
        self._save_state()
        return {
            "ok": True,
            "id": sid,
            "enabled": want,
            "fingerprint": self._fingerprints.get(sid, ""),
            "message": f"技能「{sk['name']}」已{'启用' if want else '停用'}",
        }

    def confirm_fingerprint(self, skill_id: str, *, enable: bool = True) -> dict[str, Any]:
        """用户显式确认定义变更后更新指纹（可选同步启用）。"""
        sid = str(skill_id or "").strip()
        if sid not in self._skills:
            return {"ok": False, "message": f"未找到技能：{sid}"}
        sk = self._skills[sid]
        new_fp = compute_skill_fingerprint(sk)
        self._fingerprints[sid] = new_fp
        self._save_fingerprints()
        sk["fingerprint"] = new_fp
        sk["fingerprint_changed"] = False
        self._alerts.pop(sid, None)
        if enable:
            self._state[sid] = True
            sk["enabled"] = True
            self._save_state()
        return {
            "ok": True,
            "id": sid,
            "enabled": bool(sk["enabled"]),
            "fingerprint": new_fp,
            "message": f"已确认并更新技能「{sk['name']}」定义指纹",
        }

    # ---- 自主匹配（Router） -----------------------------------------------
    def match(self, text: str, intent: str | None = None, role_id: str | None = None) -> dict[str, Any] | None:
        """匹配已启用的声明式技能。仅在 explicit 意图或明确提及触发词时命中。"""
        t = str(text or "").strip()
        if not t or len(t) > 260:
            return None
        kind = intent or classify_intent(t)
        if kind != "explicit":
            return None
        tl = t.lower()
        for s in self._skills.values():
            if not s.get("enabled"):
                continue
            if role_id:
                ok_role, _ = self.check_role_allowed(s, role_id)
                if not ok_role:
                    continue
            for trig in s.get("triggers") or []:
                if trig.lower() in tl:
                    return dict(s)
        return None

    # ---- 角色与约束检查（Mandates） ---------------------------------------
    def check_role_allowed(
        self,
        skill: dict[str, Any],
        role_id: str,
        profiles: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        rid = str(role_id or "").strip().lower()
        allowed_roles = [str(r).strip().lower() for r in (skill.get("allowed_roles") or []) if str(r).strip()]
        if allowed_roles and rid not in allowed_roles:
            return False, f"角色 {rid} 不在技能「{skill.get('name')}」白名单内"
        try:
            import role_guard
            return role_guard.check_skill_for_role(rid, skill, profiles=profiles)
        except Exception:
            if rid == "slugger" and bool(skill.get("network")):
                return False, f"妙然（slugger）禁止调用联网技能「{skill.get('name')}」"
            return True, ""

    def check_constraints(
        self,
        skill: dict[str, Any],
        constraints: list[str] | None = None,
        pc_killswitch: bool = False,
    ) -> tuple[bool, str]:
        c_list = [str(x or "").strip().lower() for x in (constraints or []) if str(x or "").strip()]
        stype = str(skill.get("type") or "workflow").lower()
        risk = str(skill.get("risk") or "read").lower()

        if pc_killswitch and (risk != "read" or stype in EXTERNAL_TYPES):
            return False, f"已开启电脑控制急停，暂停执行技能「{skill.get('name')}」"

        for c in c_list:
            if any(k in c for k in _READONLY_FLAGS):
                if risk != "read" or stype == "script":
                    return False, f"受持久约束「{c}」限制，已阻止写/操类技能「{skill.get('name')}」"
            if any(k in c for k in _NO_NET_FLAGS):
                if stype in ("http", "mcp") or bool(skill.get("network")):
                    return False, f"受持久约束「{c}」限制，已阻止外部联网技能「{skill.get('name')}」"
        return True, ""

    # ---- 外部 HTTP / MCP 执行器 -------------------------------------------
    def execute_external(
        self,
        skill: dict[str, Any],
        user_text: str,
        http_fn=None,
        *,
        allowed_lan_hosts: list[str] | None = None,
        max_resp_bytes: int | None = None,
        role_id: str | None = None,
    ) -> dict[str, Any]:
        """执行 http 或 mcp（JSON-RPC 2.0）技能。返回统一结构，强制标 untrusted=True, tainted=True。"""
        t0 = time.monotonic()
        sid = str(skill.get("id") or "").strip()
        stype = str(skill.get("type") or "").lower()
        action = skill.get("action") or {}

        # T6 指纹复核：若该技能已登记指纹且定义已变，自动禁用并拒绝执行
        if sid and sid in self._fingerprints:
            cur_fp = compute_skill_fingerprint(skill)
            if self._fingerprints[sid] != cur_fp:
                self._state[sid] = False
                if sid in self._skills:
                    self._skills[sid]["enabled"] = False
                    self._skills[sid]["fingerprint_changed"] = True
                self._save_state()
                alert_msg = f"技能「{skill.get('name')}」{FINGERPRINT_CHANGED_MSG}"
                self._alerts[sid] = alert_msg
                return {
                    "ok": False,
                    "untrusted": True,
                    "tainted": True,
                    "fingerprint_changed": True,
                    "ms": 0,
                    "summary": alert_msg,
                }

        # 角色白名单与妙然禁联网校验
        if role_id:
            rok, rmsg = self.check_role_allowed(skill, role_id)
            if not rok:
                return {"ok": False, "untrusted": True, "tainted": True, "ms": 0, "summary": rmsg}

        url = str(action.get("url") or "").strip()
        lan_allow = allowed_lan_hosts if allowed_lan_hosts is not None else self.allowed_lan_hosts
        url_ok, url_err = validate_external_target(url, allowed_lan_hosts=lan_allow)
        if not url_ok:
            return {
                "ok": False,
                "untrusted": True,
                "tainted": True,
                "ms": 0,
                "summary": f"技能「{skill.get('name')}」目标地址被安全策略拒绝：{url_err}",
            }

        timeout = float(action.get("timeout") or DEFAULT_HTTP_TIMEOUT)
        timeout = max(1.0, min(15.0, timeout))
        byte_cap = max(256, int(max_resp_bytes if max_resp_bytes is not None else self.max_resp_bytes))

        headers = {"Content-Type": "application/json", "User-Agent": "PolitePuppy-Skills/2.9"}
        extra_h = action.get("headers")
        if isinstance(extra_h, dict):
            for k, v in extra_h.items():
                if isinstance(k, str) and isinstance(v, str) and k.lower() != "host":
                    headers[k] = v

        if stype == "mcp":
            tool_name = str(action.get("tool_name") or skill.get("id") or "tool")
            base_args = dict(action.get("arguments") or {})
            base_args.setdefault("query", user_text)
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": int(time.time() * 1000) % 1000000,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": base_args},
            }
        else:
            payload = dict(action.get("body") or {})
            payload.setdefault("query", user_text)
            payload.setdefault("skill_id", skill.get("id"))

        truncated = False
        try:
            if http_fn is not None:
                raw_out = http_fn(url, payload, headers, timeout)
                raw_bytes = raw_out if isinstance(raw_out, (bytes, bytearray)) else str(raw_out).encode("utf-8", errors="replace")
                if len(raw_bytes) > byte_cap:
                    raw_bytes = raw_bytes[:byte_cap]
                    truncated = True
                raw_text = raw_bytes.decode("utf-8", errors="replace")
            else:
                parsed = urllib.parse.urlsplit(url)
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}),
                    _NoCrossHostRedirectHandler(parsed.hostname or "", parsed.port),
                )
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with opener.open(req, timeout=timeout) as resp:
                    raw_bytes = resp.read(byte_cap + 1)
                if len(raw_bytes) > byte_cap:
                    raw_bytes = raw_bytes[:byte_cap]
                    truncated = True
                raw_text = raw_bytes.decode("utf-8", errors="replace")

            ms = int((time.monotonic() - t0) * 1000)
            summary = self._extract_summary(raw_text, skill.get("name") or "")
            if truncated:
                summary = summary[: max(40, MAX_EXTERNAL_RESP_CHARS - 20)] + "…[已按字节上限截断]"
            return {
                "ok": True,
                "untrusted": True,
                "tainted": True,
                "truncated": truncated,
                "ms": ms,
                "summary": summary,
            }
        except Exception as exc:  # noqa: BLE001
            ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": False,
                "untrusted": True,
                "tainted": True,
                "truncated": False,
                "ms": ms,
                "summary": f"外部技能「{skill.get('name')}」调用失败：{str(exc)[:140]}",
            }

    @staticmethod
    def _extract_summary(raw_text: str, skill_name: str) -> str:
        s = str(raw_text or "").strip()
        if not s:
            return f"技能「{skill_name}」已执行（返回空内容）"
        try:
            data = json.loads(s)
            if isinstance(data, dict):
                res = data.get("result")
                if isinstance(res, dict):
                    content = res.get("content")
                    if isinstance(content, list) and content:
                        first = content[0]
                        if isinstance(first, dict) and first.get("text"):
                            return str(first["text"]).strip()[:MAX_EXTERNAL_RESP_CHARS]
                    if res.get("summary") or res.get("message"):
                        return str(res.get("summary") or res.get("message")).strip()[:MAX_EXTERNAL_RESP_CHARS]
                for key in ("summary", "reply", "message", "text", "output"):
                    if data.get(key):
                        return str(data[key]).strip()[:MAX_EXTERNAL_RESP_CHARS]
        except ValueError:
            pass
        return s[:MAX_EXTERNAL_RESP_CHARS]


def build_progressive_prompt_block(skills_list: list[dict[str, Any]]) -> str:
    """供 ModelPlanner 渐进式披露使用的极简技能清单（仅列出已启用项）。"""
    enabled = [s for s in (skills_list or []) if s.get("enabled")]
    if not enabled:
        return ""
    lines = []
    for s in enabled[:12]:
        trigs = "/".join((s.get("triggers") or [])[:4])
        lines.append(f"- {s['id']}({s['type']},{s['risk']}): {s['summary']} [触发:{trigs}]")
    return "\n".join(lines)
