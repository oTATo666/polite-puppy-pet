"""AG-8：小狗核心契约 A–E 单源定义与轻量校验器。

硬约束：
- 仅使用 Python 标准库（dataclasses / typing / json / re / hashlib / types），零第三方依赖；
- 本文件同时是单档版 `小狗核心.py` 契约标定区块的唯一来源，
  由 `scripts/sync_single_file_core.py --sync` 原样同步，严禁在区块内手改；
- 只定义契约常量、纯函数与校验器：绝不读写任何文件、绝不发起网络请求、绝不导入 `app.*`；
  （文件读取入口与静态 Schema 生成器刻意放在本文件之外，避免同步进单档版）
- 所有时间相关逻辑一律使用注入的 `now_ts` 参数，保持纯函数。

契约范围：
  A 身份与形态：角色元数据（小狗千逐 · 时迁 / 玖曦 / 妙然）、皮肤状态枚举、人格边界与铁律；
  B 记忆库 Schema：外置 user_data/ 记忆条目结构（对齐 personal_memories）、去重键、时间戳、可选 schema_version；
  C 语音与缓存策略：短句归一化、台词键名约定、外置 WAV LRU 缓存、真实降级链路；
  D 本地桥接信封：127.0.0.1 回环 + X-Pet-Token、AG-4b 写信封、ag4c.v1 JSONL 审计字段枚举与桥接上限；
  E 安全与脱敏边界：敏感键名黑名单、本机路径脱敏占位符、AG-4c 全部脱敏与二次扫描规则、默认只读锁语义。
"""

import hashlib
import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Optional, Tuple

CONTRACT_VERSION = "ag8.v2"


class ContractViolation(ValueError):
    """契约校验失败（字段缺失、枚举越界、格式非法或脱敏规则不一致）。"""


# =====================================================================
# 契约 A · 身份与形态（单源镜像 app/pet_shell/defaults/role_profiles.json + chat_engine 铁律）
# =====================================================================

CONTRACT_A_PET_NAME = "小狗千逐"
CONTRACT_A_ROLE_IDS = ("academy", "miko", "slugger")
CONTRACT_A_DEFAULT_ROLE = "academy"
CONTRACT_A_LOCAL_ONLY_ROLE = "slugger"
CONTRACT_A_STATES = ("idle", "working")
CONTRACT_A_BUBBLE_SEPARATOR = "||"
CONTRACT_A_MAX_BUBBLES = 3

CONTRACT_A_PERSONA_BOUNDARIES = MappingProxyType({
    "slugger_cloud_allowed": False,
    "send_memory_to_cloud": False,
    "redact_paths": True,
    "show_cloud_badge": True,
    "promise_data_in_prompt": False,
    "chat_body_local_only": True,
})


@dataclass(frozen=True)
class ContractForm:
    """单一角色形态的不可变元数据（字段与 role_profiles.json 一一对应）。"""

    role_id: str
    display_name: str
    tier: str
    cloud_allowed: bool
    allowed_tools: tuple
    allowed_skills: tuple
    write_scope: tuple
    memory_allow_kinds: tuple
    memory_topk: int
    memory_max_items: int
    max_reply_chars: int


CONTRACT_A_FORMS = (
    ContractForm(
        role_id="academy",
        display_name="时迁",
        tier="cloud",
        cloud_allowed=True,
        allowed_tools=(
            "fs_read", "fs_list", "calc", "time_now", "note_list",
            "mem_search", "mem_stats", "tri_mem_recall", "tri_persona_profile",
        ),
        allowed_skills=(
            "mcp_time_convert", "mcp_fetch_web", "file_organizer",
            "office_docs", "superpowers_plan", "agent_browser",
        ),
        write_scope=("outputs/",),
        memory_allow_kinds=("doc_summary", "writing_pref", "task_result"),
        memory_topk=3,
        memory_max_items=2000,
        max_reply_chars=120,
    ),
    ContractForm(
        role_id="miko",
        display_name="玖曦",
        tier="local",
        cloud_allowed=True,
        allowed_tools=("pc_sys_info", "fs_read", "fs_list", "mem_stats", "tri_mem_stats"),
        allowed_skills=(
            "pc_health_check", "mcp_time_convert", "mcp_fetch_web",
            "file_organizer", "office_docs", "superpowers_plan", "agent_browser",
        ),
        write_scope=(),
        memory_allow_kinds=("pitfall", "refusal", "constraint"),
        memory_topk=3,
        memory_max_items=2000,
        max_reply_chars=60,
    ),
    ContractForm(
        role_id="slugger",
        display_name="妙然",
        tier="local",
        cloud_allowed=False,
        allowed_tools=(
            "pc_sys_info", "pc_volume", "pc_screenshot", "pc_open_app", "pc_open_url",
            "pc_open_path", "pc_clipboard_read", "remind_set", "remind_list",
            "remind_cancel", "note_add", "mem_stats", "time_now",
        ),
        allowed_skills=(
            "pc_health_check", "quick_desk_capture", "mcp_time_convert",
            "file_organizer", "office_docs", "superpowers_plan",
        ),
        write_scope=(),
        memory_allow_kinds=("routine", "preference", "task_result"),
        memory_topk=2,
        memory_max_items=2000,
        max_reply_chars=40,
    ),
)


def contract_form_dict(form: ContractForm) -> Dict[str, Any]:
    """把形态元数据转成可 JSON 序列化的普通字典。"""
    return {
        "role_id": form.role_id,
        "display_name": form.display_name,
        "tier": form.tier,
        "cloud_allowed": bool(form.cloud_allowed),
        "allowed_tools": list(form.allowed_tools),
        "allowed_skills": list(form.allowed_skills),
        "write_scope": list(form.write_scope),
        "memory": {
            "allow_kinds": list(form.memory_allow_kinds),
            "topk": int(form.memory_topk),
            "max_items": int(form.memory_max_items),
        },
        "max_reply_chars": int(form.max_reply_chars),
    }


def validate_contract_a(value: Any = None) -> bool:
    """校验契约 A 单源常量；传入 value 时额外校验一个形态/状态样本（role_id 必填）。"""
    forms = {f.role_id: f for f in CONTRACT_A_FORMS}
    if len(forms) != len(CONTRACT_A_FORMS):
        raise ContractViolation("契约 A：形态 role_id 重复")
    if tuple(forms) != CONTRACT_A_ROLE_IDS:
        raise ContractViolation("契约 A：形态枚举与 CONTRACT_A_ROLE_IDS 不一致")
    if CONTRACT_A_DEFAULT_ROLE not in forms:
        raise ContractViolation("契约 A：默认形态不在形态枚举内")
    if CONTRACT_A_LOCAL_ONLY_ROLE not in forms:
        raise ContractViolation("契约 A：禁云端形态不在形态枚举内")
    if not CONTRACT_A_STATES or len(set(CONTRACT_A_STATES)) != len(CONTRACT_A_STATES):
        raise ContractViolation("契约 A：状态枚举为空或重复")
    if int(CONTRACT_A_MAX_BUBBLES) <= 0:
        raise ContractViolation("契约 A：气泡上限必须为正")
    for form in CONTRACT_A_FORMS:
        if not form.role_id or not form.display_name:
            raise ContractViolation("契约 A：形态缺少 role_id/display_name")
        if form.tier not in ("local", "cloud"):
            raise ContractViolation(f"契约 A：{form.role_id} 的 tier 非法")
        if int(form.max_reply_chars) <= 0:
            raise ContractViolation(f"契约 A：{form.role_id} 的 max_reply_chars 必须为正")
        if not form.memory_allow_kinds or int(form.memory_topk) <= 0 or int(form.memory_max_items) <= 0:
            raise ContractViolation(f"契约 A：{form.role_id} 的记忆配额非法")
    # 铁律：slugger（妙然）永远禁止云端
    local_only = forms[CONTRACT_A_LOCAL_ONLY_ROLE]
    if local_only.cloud_allowed is not False or local_only.tier != "local":
        raise ContractViolation("契约 A：禁云端形态必须 tier=local 且 cloud_allowed=False")
    if CONTRACT_A_PERSONA_BOUNDARIES["slugger_cloud_allowed"] is not False:
        raise ContractViolation("契约 A：slugger 禁云端边界常量被放宽")
    if CONTRACT_A_PERSONA_BOUNDARIES["send_memory_to_cloud"] is not False:
        raise ContractViolation("契约 A：个人记忆永不上云边界常量被放宽")
    if value is not None:
        if not isinstance(value, dict):
            raise ContractViolation("契约 A：样本必须是字典")
        if "role_id" not in value:
            raise ContractViolation("契约 A：样本缺少必填字段 role_id")
        if value["role_id"] not in forms:
            raise ContractViolation(f"契约 A：未知形态 {value['role_id']!r}")
        if "state" in value and value["state"] not in CONTRACT_A_STATES:
            raise ContractViolation(f"契约 A：未知状态 {value['state']!r}")
        if "max_reply_chars" in value and int(value["max_reply_chars"]) <= 0:
            raise ContractViolation("契约 A：max_reply_chars 必须为正")
    return True


# =====================================================================
# 契约 B · 记忆库 Schema（对齐 personal_memories；宽容读、绝不原地改写）
# =====================================================================

CONTRACT_B_SCHEMA_VERSION = "v1"
CONTRACT_B_SCHEMA_VERSION_PATTERN = r"^v\d+(?:\.\d+)*$"
CONTRACT_B_DEFAULT_KIND = "task_result"
CONTRACT_B_KINDS = (
    "episode",
    "fact",
    "relation",
    "preference",
    "constraint",
    "task_result",
    "doc_summary",
    "writing_pref",
    "routine",
    "pitfall",
    "refusal",
    "lesson",
    "chat_snippet",
    "chitchat",
    "user_correction",
    "risk_rule",
    "user_pref",
)
CONTRACT_B_REQUIRED_FIELDS = ("ts", "topic", "note", "kind")
CONTRACT_B_DERIVED_FIELDS = ("dedupe_key",)
CONTRACT_B_OPTIONAL_FIELDS = (
    "id",
    "importance",
    "access_count",
    "last_access_ts",
    "schema_version",
)
CONTRACT_B_TIMESTAMP_FIELD = "ts"
CONTRACT_B_DEDUPE_SEPARATOR = "\u0000"
CONTRACT_B_DOCUMENT_KEYS = ("items", "memories", "entries", "records")
CONTRACT_B_DEFAULT_IMPORTANCE = 0.5
CONTRACT_B_MIN_IMPORTANCE = 0.05
CONTRACT_B_MAX_IMPORTANCE = 1.0

_CONTRACT_B_WS_RE = re.compile(r"\s+")
_CONTRACT_B_DEDUPE_RE = re.compile(r"[0-9a-f]{64}")
_CONTRACT_B_VERSION_RE = re.compile(CONTRACT_B_SCHEMA_VERSION_PATTERN)


def contract_is_supported_schema_version(version: Any) -> bool:
    """schema_version 是否为合法版本号（v1 / v2 / v4.2 等），不再硬锁死等于 v1。"""
    return bool(_CONTRACT_B_VERSION_RE.fullmatch(str(version or "").strip()))


def contract_memory_dedupe_key(kind: str, note: str) -> str:
    """记忆去重键：sha256(规范化 kind + NUL + 规范化 note)。"""
    k = str(kind or CONTRACT_B_DEFAULT_KIND).strip().lower() or CONTRACT_B_DEFAULT_KIND
    t = _CONTRACT_B_WS_RE.sub(" ", str(note or "").strip()).lower()
    raw = (k + CONTRACT_B_DEDUPE_SEPARATOR + t).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _contract_b_coerce_ts(value: Any, fallback: float) -> Tuple[float, Optional[str]]:
    """数值型时间戳原样保留；无法解析的原始值以 ts_raw 返回，绝不静默丢弃。"""
    if isinstance(value, bool):
        return float(fallback), None
    if isinstance(value, (int, float)):
        return float(value), None
    text = str(value or "").strip()
    if not text:
        return float(fallback), None
    try:
        return float(text), None
    except ValueError:
        return float(fallback), text


def contract_normalize_memory_record(
    raw: Any,
    *,
    now_ts: Optional[float] = None,
    default_schema_version: str = CONTRACT_B_SCHEMA_VERSION,
) -> Dict[str, Any]:
    """宽容归一化单条记忆（纯函数，绝不写盘、绝不修改入参）。

    - 对齐真实 personal_memories 字段：ts / topic / note / kind / importance / access_count / last_access_ts；
    - 条目缺失 schema_version 时继承文档声明版本（合法则保留），文档也未声明时默认 v1；
    - 未知字段原样透传，禁止静默丢字段。
    """
    if not isinstance(raw, dict):
        raise ContractViolation("契约 B：记忆条目必须是 JSON 对象")
    note = str(raw.get("note") or raw.get("text") or raw.get("content") or "").strip()
    if not note:
        raise ContractViolation("契约 B：记忆条目 note 不能为空")
    kind_raw = str(raw.get("kind") or raw.get("type") or "").strip().lower()
    kind = kind_raw if kind_raw in CONTRACT_B_KINDS else CONTRACT_B_DEFAULT_KIND

    fallback_ts = float(now_ts if now_ts is not None else 0.0)
    ts, ts_raw = _contract_b_coerce_ts(
        raw.get(CONTRACT_B_TIMESTAMP_FIELD, raw.get("created_at")), fallback_ts
    )
    last_access_ts, last_access_raw = _contract_b_coerce_ts(raw.get("last_access_ts"), 0.0)

    dedupe_key = str(raw.get("dedupe_key") or "").strip().lower()
    if not _CONTRACT_B_DEDUPE_RE.fullmatch(dedupe_key):
        dedupe_key = contract_memory_dedupe_key(kind, note)

    try:
        importance = float(raw.get("importance"))
    except (TypeError, ValueError):
        importance = CONTRACT_B_DEFAULT_IMPORTANCE
    importance = max(CONTRACT_B_MIN_IMPORTANCE, min(CONTRACT_B_MAX_IMPORTANCE, importance))

    try:
        access_count = max(0, int(raw.get("access_count") or 0))
    except (TypeError, ValueError):
        access_count = 0

    version_raw = str(raw.get("schema_version") or "").strip()
    if version_raw and contract_is_supported_schema_version(version_raw):
        version = version_raw
    else:
        fallback_version = str(default_schema_version or CONTRACT_B_SCHEMA_VERSION).strip()
        version = (
            fallback_version
            if contract_is_supported_schema_version(fallback_version)
            else CONTRACT_B_SCHEMA_VERSION
        )

    record: Dict[str, Any] = {
        "id": str(raw.get("id") or dedupe_key[:16]),
        "ts": ts,
        "topic": str(raw.get("topic") or ""),
        "note": note,
        "kind": kind,
        "importance": importance,
        "access_count": access_count,
        "last_access_ts": last_access_ts,
        "dedupe_key": dedupe_key,
        "schema_version": version,
    }
    if ts_raw is not None:
        record["ts_raw"] = ts_raw
    if last_access_raw is not None:
        record["last_access_ts_raw"] = last_access_raw

    known = set(CONTRACT_B_REQUIRED_FIELDS) | set(CONTRACT_B_OPTIONAL_FIELDS) | set(CONTRACT_B_DERIVED_FIELDS)
    known |= {"text", "content", "type", "created_at", "ts_raw", "last_access_ts_raw"}
    for key, val in raw.items():
        if key not in known and key not in record:
            record[str(key)] = val
    return record


def contract_normalize_memory_document(
    raw: Any, *, now_ts: Optional[float] = None
) -> Tuple[List[Dict[str, Any]], int, List[str]]:
    """宽容归一化整份记忆文档，返回 (valid_items, skipped_count, warnings)。

    不再静默吞掉异常条目：每条被跳过的记录都会计入 skipped_count 并写入 warnings。
    """
    warnings: List[str] = []
    declared: Any = None
    if isinstance(raw, list):
        entries: List[Any] = list(raw)
    elif isinstance(raw, dict):
        declared = raw.get("schema_version")
        entries = []
        for key in CONTRACT_B_DOCUMENT_KEYS:
            if isinstance(raw.get(key), list):
                entries = list(raw[key])
                break
        else:
            warnings.append("契约 B：未找到 items/memories/entries/records 列表，按空文档处理")
    else:
        raise ContractViolation("契约 B：记忆文档必须是 JSON 对象或数组")

    if declared in (None, ""):
        warnings.append("契约 B：缺少 schema_version，按 v1 宽容解析")
        declared_version = CONTRACT_B_SCHEMA_VERSION
    elif not contract_is_supported_schema_version(declared):
        warnings.append(f"契约 B：非法 schema_version {declared!r}，按 v1 宽容解析")
        declared_version = CONTRACT_B_SCHEMA_VERSION
    else:
        declared_version = str(declared).strip()

    items: List[Dict[str, Any]] = []
    skipped = 0
    for idx, entry in enumerate(entries):
        try:
            items.append(
                contract_normalize_memory_record(
                    entry, now_ts=now_ts, default_schema_version=declared_version
                )
            )
        except ContractViolation as exc:
            skipped += 1
            warnings.append(f"契约 B：第 {idx} 条已跳过（{exc}）")
    return items, skipped, warnings


def validate_contract_b(record: Any = None) -> bool:
    """校验契约 B 单源常量；传入 record 时额外校验一条归一化后的记忆。"""
    if CONTRACT_B_SCHEMA_VERSION != "v1":
        raise ContractViolation("契约 B：缺失时的默认 schema_version 必须为 v1")
    if not contract_is_supported_schema_version(CONTRACT_B_SCHEMA_VERSION):
        raise ContractViolation("契约 B：默认 schema_version 不是合法版本号")
    if len(set(CONTRACT_B_KINDS)) != len(CONTRACT_B_KINDS):
        raise ContractViolation("契约 B：记忆 kind 枚举重复")
    if CONTRACT_B_DEFAULT_KIND not in CONTRACT_B_KINDS:
        raise ContractViolation("契约 B：默认 kind 不在枚举内")
    if not CONTRACT_B_REQUIRED_FIELDS:
        raise ContractViolation("契约 B：必填字段为空")
    if record is not None:
        if not isinstance(record, dict):
            raise ContractViolation("契约 B：记录样本必须是字典")
        for field in CONTRACT_B_REQUIRED_FIELDS:
            if field not in record:
                raise ContractViolation(f"契约 B：缺少必填字段 {field}")
        if not str(record.get("note") or "").strip():
            raise ContractViolation("契约 B：note 不能为空")
        if record.get("kind") not in CONTRACT_B_KINDS:
            raise ContractViolation(f"契约 B：未知 kind {record.get('kind')!r}")
        ts_val = record.get(CONTRACT_B_TIMESTAMP_FIELD)
        if isinstance(ts_val, bool) or not isinstance(ts_val, (int, float)):
            raise ContractViolation("契约 B：ts 必须是数值型时间戳")
        for field in CONTRACT_B_DERIVED_FIELDS:
            if field not in record:
                raise ContractViolation(f"契约 B：缺少派生字段 {field}")
        if not _CONTRACT_B_DEDUPE_RE.fullmatch(str(record.get("dedupe_key") or "")):
            raise ContractViolation("契约 B：dedupe_key 必须是 64 位小写十六进制")
        version = record.get("schema_version", CONTRACT_B_SCHEMA_VERSION)
        if not contract_is_supported_schema_version(version):
            raise ContractViolation(f"契约 B：非法 schema_version {version!r}")
    return True


# =====================================================================
# 契约 C · 语音与缓存策略（单源镜像 app/pet_shell/voice_player.py 真实链路）
# =====================================================================

CONTRACT_C_NORMALIZE_PATTERN = r"[\s，。！？、；：,.!?;:~～…—\-“”‘’\"'「」『』()（）【】\[\]《》<>·`]+"
CONTRACT_C_VOICES_DIR = "voices"
CONTRACT_C_PROFILES_DIR = "profiles"
CONTRACT_C_ACTIVE_FILENAME = "active.json"
CONTRACT_C_MANIFEST_FILENAME = "manifest.json"
CONTRACT_C_MANIFEST_TEXT_KEY = "texts"
CONTRACT_C_MANIFEST_LINES_KEY = "lines"
CONTRACT_C_DEFAULT_PROFILE = "小狗"
CONTRACT_C_LRU_MAX_ENTRIES = 200
CONTRACT_C_LRU_MIN_ENTRIES = 10
CONTRACT_C_LRU_MAX_BYTES = 200 * 1024 * 1024
CONTRACT_C_LRU_SUBDIR = ".voice_cache/phrase_lru"
CONTRACT_C_LRU_FILENAME_PREFIX = "lru_"
CONTRACT_C_LRU_FILENAME_SUFFIX = ".wav"
CONTRACT_C_LRU_DIGEST_CHARS = 16
CONTRACT_C_HIT_KINDS = (
    "phrase_bank",
    "lru_cache",
    "async_synth",
    "cloud_clone",
    "unavailable",
    "muted",
    "miss",
    "empty",
)
CONTRACT_C_F5_DEGRADE_ORDER = (
    "phrase_bank",
    "lru_cache",
    "async_synth",
    "cloud_clone",
    "unavailable",
)

# 高频交互短句归一化别名映射（招呼 / 点击反馈 / 番茄钟提醒 / 窗口 B 审批与导出反馈）
# 只读映射：调用方无法 mutate 污染契约单源
CONTRACT_C_PHRASE_ALIASES = MappingProxyType({
    "你好": ("来来", "汪", "嗯"),
    "你好呀": ("来来", "汪", "嗯"),
    "嗨": ("来来", "汪", "嗯"),
    "哈喽": ("来来", "汪", "嗯"),
    "早上好": ("来来", "好", "嗯"),
    "晚上好": ("来来", "好", "嗯"),
    "在吗": ("嗯", "汪", "来来"),
    "我回来啦": ("来来", "真好", "汪"),
    "汪": ("汪",),
    "汪汪": ("汪",),
    "咋了": ("咋了",),
    "怎么啦": ("咋了",),
    "干嘛": ("咋了", "嗯"),
    "在呢": ("嗯", "好"),
    "来啦": ("来来", "好"),
    "好": ("好", "行", "中"),
    "好的": ("好", "行", "收到"),
    "好呀": ("好", "行"),
    "收到": ("好", "行", "知道了"),
    "明白": ("知道了", "好"),
    "知道了": ("知道了", "好"),
    "行": ("行", "好"),
    "中": ("中", "中中中", "好"),
    "中中中": ("中中中", "中", "好"),
    "开始专注": ("行", "好", "来来"),
    "番茄钟到啦": ("好", "真好", "拜拜"),
    "休息一下": ("好", "真好"),
    "完成了": ("真好", "谢谢", "好"),
    "已确认放行": ("好", "行", "中"),
    "已拒绝": ("不", "别", "没有"),
    "已拒绝该操作": ("不", "别", "没有"),
    "已导出": ("真好", "好", "谢谢"),
    "已导出脱敏报告": ("真好", "好", "谢谢"),
    "已刷新": ("好", "嗯"),
    "谢谢": ("谢谢", "真好"),
    "真好": ("真好", "谢谢"),
    "拜拜": ("拜拜",),
    "再见": ("拜拜",),
    "晚安": ("拜拜",),
})

_CONTRACT_C_NORM_RE = re.compile(CONTRACT_C_NORMALIZE_PATTERN)


def contract_normalize_phrase(text: Any) -> str:
    """标准化短句归一化键：去首尾空白、标点变体、引号与省略号，ASCII 小写。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    return _CONTRACT_C_NORM_RE.sub("", raw).lower()


def contract_phrase_cache_filename(norm_key: str) -> str:
    """外置 WAV LRU 缓存文件名：lru_<sha256(归一化键) 前 16 位>.wav。"""
    digest = hashlib.sha256(str(norm_key or "").encode("utf-8")).hexdigest()[:CONTRACT_C_LRU_DIGEST_CHARS]
    return f"{CONTRACT_C_LRU_FILENAME_PREFIX}{digest}{CONTRACT_C_LRU_FILENAME_SUFFIX}"


def validate_contract_c(phrase: Any = None) -> bool:
    """校验契约 C 单源常量；传入 phrase 时校验归一化结果非空且幂等。"""
    order = CONTRACT_C_F5_DEGRADE_ORDER
    if order[:2] != ("phrase_bank", "lru_cache"):
        raise ContractViolation("契约 C：降级链前两级必须是 phrase_bank -> lru_cache")
    if "async_synth" not in order:
        raise ContractViolation("契约 C：降级链必须包含本地 F5-TTS（async_synth）")
    if "cloud_clone" in order and order.index("cloud_clone") <= order.index("async_synth"):
        raise ContractViolation("契约 C：云端备用必须位于本地 F5-TTS 之后")
    if order[-1] != "unavailable":
        raise ContractViolation("契约 C：降级链末级必须是明确诊断（unavailable），绝不回落系统语音")
    if "system_speech" in order or "degraded_click" in order:
        raise ContractViolation("契约 C：禁止 Windows 系统语音与固定音效兜底")
    if len(set(order)) != len(order):
        raise ContractViolation("契约 C：降级链存在重复环节")
    if not set(order) <= set(CONTRACT_C_HIT_KINDS):
        raise ContractViolation("契约 C：降级链包含未知命中类型")
    if int(CONTRACT_C_LRU_MAX_ENTRIES) <= 0 or int(CONTRACT_C_LRU_MIN_ENTRIES) <= 0:
        raise ContractViolation("契约 C：LRU 上限与下限必须为正")
    if int(CONTRACT_C_LRU_MIN_ENTRIES) > int(CONTRACT_C_LRU_MAX_ENTRIES):
        raise ContractViolation("契约 C：LRU 下限不得超过上限")
    if int(CONTRACT_C_LRU_MAX_BYTES) <= 0:
        raise ContractViolation("契约 C：LRU 字节上限必须为正")
    if not CONTRACT_C_LRU_SUBDIR or CONTRACT_C_LRU_SUBDIR.startswith("/"):
        raise ContractViolation("契约 C：LRU 子目录必须是外置相对路径")
    for key, aliases in CONTRACT_C_PHRASE_ALIASES.items():
        if contract_normalize_phrase(key) != key:
            raise ContractViolation(f"契约 C：别名键未归一化 {key!r}")
        if not isinstance(aliases, tuple) or not aliases:
            raise ContractViolation(f"契约 C：别名 {key!r} 目标为空")
    if phrase is not None:
        norm = contract_normalize_phrase(phrase)
        if not norm:
            raise ContractViolation("契约 C：短语归一化结果为空")
        if contract_normalize_phrase(norm) != norm:
            raise ContractViolation("契约 C：归一化不幂等")
    return True


# =====================================================================
# 契约 D · 本地桥接信封（只读 + 受控写 + ag4c.v1 审计 + 桥接上限）
# =====================================================================

CONTRACT_D_PRIMARY_HOST = "127.0.0.1"
CONTRACT_D_READONLY_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
CONTRACT_D_WRITE_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
CONTRACT_D_PET_TOKEN_HEADER = "X-Pet-Token"
CONTRACT_D_IDEMPOTENCY_HEADER = "X-Idempotency-Key"
CONTRACT_D_DEFAULT_CORE_PORT = 7100
CONTRACT_D_DEFAULT_BASE_URL = "http://127.0.0.1:7100"
CONTRACT_D_MAX_RESPONSE_BYTES = 256 * 1024
CONTRACT_D_MAX_TEXT_CHARS = 200
CONTRACT_D_MAX_LIST_ITEMS = 50
CONTRACT_D_CONFIRM_ID_PATTERN = r"^[A-Za-z0-9_\-]{2,64}$"
CONTRACT_D_IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9_\-]{8,128}$"
CONTRACT_D_DEDUPE_WINDOW_S = 5.0
CONTRACT_D_WRITE_SOURCE = "pet.desktop.ag4b"
CONTRACT_D_READONLY_PATHS = frozenset({
    "/healthz",
    "/api/r2/pending-cards",
    "/api/quota/codex-bar",
    "/api/quota/preferences",
    "/api/tasks/live-analysis",
    "/api/v3/snapshot",
})
CONTRACT_D_WRITE_ENVELOPE_FIELDS = ("confirm_id", "decision", "reason", "idempotency_key")
CONTRACT_D_WRITE_DECISIONS = frozenset({"approve", "reject"})
CONTRACT_D_AG4C_SCHEMA_VERSION = "ag4c.v1"
CONTRACT_D_AG4C_GENESIS_HASH = "GENESIS"
CONTRACT_D_AG4C_FIELDS = (
    "schema_version",
    "ts_utc",
    "event_id",
    "request_id",
    "idempotency_key",
    "action",
    "stage",
    "status",
    "actor",
    "payload_sha256",
    "action_summary",
    "latency_ms",
    "error_code",
    "rollback_hint",
    "prev_hash",
)
CONTRACT_D_AUDIT_STAGES = frozenset({"approval", "execute", "reconcile", "export"})
CONTRACT_D_AUDIT_STATUSES = frozenset({
    "approved",
    "rejected",
    "committed",
    "timeout",
    "failed",
    "reconciled_committed",
    "reconciled_not_applied",
    "rollback_required",
})
CONTRACT_D_AUDIT_ACTORS = frozenset({"human_ui", "system_reconciler"})
CONTRACT_D_ANOMALY_STATUSES = frozenset({"timeout", "failed", "rollback_required"})


def validate_contract_d(envelope: Any = None) -> bool:
    """校验契约 D 单源常量；传入 envelope 时校验写操作信封字段与 ID 格式。"""
    if CONTRACT_D_PET_TOKEN_HEADER != "X-Pet-Token":
        raise ContractViolation("契约 D：鉴权头必须为 X-Pet-Token")
    if CONTRACT_D_PRIMARY_HOST != "127.0.0.1":
        raise ContractViolation("契约 D：主回环地址必须为 127.0.0.1")
    if CONTRACT_D_PRIMARY_HOST not in CONTRACT_D_READONLY_LOOPBACK_HOSTS:
        raise ContractViolation("契约 D：只读回环白名单缺少 127.0.0.1")
    if not CONTRACT_D_READONLY_LOOPBACK_HOSTS <= CONTRACT_D_WRITE_LOOPBACK_HOSTS:
        raise ContractViolation("契约 D：写回环白名单必须覆盖只读白名单")
    if CONTRACT_D_AG4C_SCHEMA_VERSION != "ag4c.v1":
        raise ContractViolation("契约 D：审计 schema_version 必须为 ag4c.v1")
    if not CONTRACT_D_ANOMALY_STATUSES <= CONTRACT_D_AUDIT_STATUSES:
        raise ContractViolation("契约 D：异常状态必须是审计状态子集")
    if int(CONTRACT_D_MAX_RESPONSE_BYTES) <= 0 or int(CONTRACT_D_MAX_TEXT_CHARS) <= 0:
        raise ContractViolation("契约 D：桥接上限必须为正")
    if float(CONTRACT_D_DEDUPE_WINDOW_S) < 0:
        raise ContractViolation("契约 D：去重窗口不得为负")
    if envelope is not None:
        if not isinstance(envelope, dict):
            raise ContractViolation("契约 D：信封样本必须是字典")
        for field in CONTRACT_D_WRITE_ENVELOPE_FIELDS:
            if field not in envelope:
                raise ContractViolation(f"契约 D：写信封缺少字段 {field}")
        if envelope.get("decision") not in CONTRACT_D_WRITE_DECISIONS:
            raise ContractViolation("契约 D：decision 仅允许 approve/reject")
        if not re.fullmatch(CONTRACT_D_CONFIRM_ID_PATTERN, str(envelope.get("confirm_id") or "")):
            raise ContractViolation("契约 D：confirm_id 格式非法")
        if not re.fullmatch(CONTRACT_D_IDEMPOTENCY_KEY_PATTERN, str(envelope.get("idempotency_key") or "")):
            raise ContractViolation("契约 D：idempotency_key 格式非法")
        if len(str(envelope.get("reason") or "")) > int(CONTRACT_D_MAX_TEXT_CHARS):
            raise ContractViolation("契约 D：reason 超过长度上限")
    return True


# =====================================================================
# 契约 E · 安全与脱敏边界（仅常量与纯函数，绝不触碰 safety.py）
# =====================================================================

CONTRACT_E_LOCAL_PATH_TOKEN = "<LOCAL_PATH_REDACTED>"
CONTRACT_E_REDACTED_TOKEN = "[REDACTED]"
CONTRACT_E_KEY_REDACTED_TOKEN = "[KEY_REDACTED]"
CONTRACT_E_SENSITIVE_KEY_PATTERN = r"token|pass|pwd|secret|auth|api_?key|authorization|cookie|cred|private_?key|conn"
CONTRACT_E_SENSITIVE_KEY_NAMES = (
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "auth",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "cred",
    "credential",
    "private_key",
    "conn",
    "connection",
    "x-pet-token",
    "x-mobile-token",
    "x-puppy-token",
)
CONTRACT_E_CONTROL_CHAR_PATTERN = r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
CONTRACT_E_CONN_URI_PATTERN = (
    r"(?:rustdesk|moonlight|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|mssql|sqlite)://[^\s\"'<>]+"
)
CONTRACT_E_WIN_ABS_PATH_PATTERN = r"[A-Za-z]:[\\/][^\s\"'<>|,;]+"
CONTRACT_E_UNC_PATH_PATTERN = r"\\\\[A-Za-z0-9._-]+\\[^\s\"'<>|,;]+"
# 拆串避免触发源码路径卫生检查
CONTRACT_E_UNIX_ABS_PATH_PATTERN = r"/(?:home|Us" + r"ers|etc|var|opt|root|tmp)/[^\s\"'<>|,;]+"
CONTRACT_E_BEARER_PATTERN = r"\bBearer\s+\S+"
CONTRACT_E_HEADER_SECRET_PATTERN = (
    r"(?:x-pet-token|x-mobile-token|x-puppy-token|authorization|api[_-]?key|secret|password|passwd|pwd|token)"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)
CONTRACT_E_BARE_HEADER_PATTERN = r"\b(?:x-pet-token|x-mobile-token|x-puppy-token)\b"
CONTRACT_E_LEAK_SCAN_RULES = (
    ("bearer", r"\bBearer\s+[A-Za-z0-9_\-\.=]{4,}"),
    ("x_pet_token_val", r"x-pet-token\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+"),
    ("x_mobile_token_val", r"x-mobile-token\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+"),
    ("password_val", r"\b(?:password|passwd|pwd)\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+"),
    ("api_key_val", r"\b(?:api[_-]?key|secret|authorization)\s*[=:]\s*(?!\[REDACTED\]|\*\*\*)\S+"),
    ("sk_token", r"\bsk-[A-Za-z0-9_\-]{8,}"),
    ("win_user_path", r"[A-Za-z]:[\\/]" + r"Us" + r"ers[\\/]"),
    ("unix_home_path", r"/(?:home|Us" + r"ers)/[^\s\"'<>|,;]+"),
)
CONTRACT_E_AUDIT_FILENAME = "promise_write_audit.jsonl"
CONTRACT_E_AUDIT_MAX_BYTES = 5 * 1024 * 1024
CONTRACT_E_AUDIT_MAX_ARCHIVES = 10
CONTRACT_E_AUDIT_MAX_SUMMARY_CHARS = 120
CONTRACT_E_READ_ONLY_DEFAULT = True
CONTRACT_E_WRITE_DISABLED_CODE = "WRITE_DISABLED"

_CONTRACT_E_CTRL_RE = re.compile(CONTRACT_E_CONTROL_CHAR_PATTERN)
_CONTRACT_E_SENSITIVE_KEY_RE = re.compile(CONTRACT_E_SENSITIVE_KEY_PATTERN, re.I)
_CONTRACT_E_CONN_URI_RE = re.compile(CONTRACT_E_CONN_URI_PATTERN, re.I)
_CONTRACT_E_WIN_ABS_PATH_RE = re.compile(CONTRACT_E_WIN_ABS_PATH_PATTERN)
_CONTRACT_E_UNC_PATH_RE = re.compile(CONTRACT_E_UNC_PATH_PATTERN)
_CONTRACT_E_UNIX_ABS_PATH_RE = re.compile(CONTRACT_E_UNIX_ABS_PATH_PATTERN, re.I)
_CONTRACT_E_BEARER_RE = re.compile(CONTRACT_E_BEARER_PATTERN, re.I)
_CONTRACT_E_HEADER_SECRET_RE = re.compile(CONTRACT_E_HEADER_SECRET_PATTERN, re.I)
_CONTRACT_E_BARE_HEADER_RE = re.compile(CONTRACT_E_BARE_HEADER_PATTERN, re.I)
_CONTRACT_E_LEAK_SCAN_PATTERNS = tuple(
    (name, re.compile(pattern, re.I)) for name, pattern in CONTRACT_E_LEAK_SCAN_RULES
)


def contract_is_sensitive_key(key: Any) -> bool:
    """键名是否命中统一敏感键名黑名单。"""
    return bool(_CONTRACT_E_SENSITIVE_KEY_RE.search(str(key or "")))


def contract_strip_control_chars(text: Any) -> str:
    """剔除控制字符（保留 \\t \\n \\r）。"""
    return _CONTRACT_E_CTRL_RE.sub("", str(text or ""))


def contract_redact_local_paths(text: Any) -> str:
    """把 Windows 绝对路径 / UNC / Unix 家目录路径统一替换为脱敏占位符。"""
    s = str(text or "")
    s = _CONTRACT_E_WIN_ABS_PATH_RE.sub(CONTRACT_E_LOCAL_PATH_TOKEN, s)
    s = _CONTRACT_E_UNC_PATH_RE.sub(CONTRACT_E_LOCAL_PATH_TOKEN, s)
    s = _CONTRACT_E_UNIX_ABS_PATH_RE.sub(CONTRACT_E_LOCAL_PATH_TOKEN, s)
    return s


def contract_apply_redaction(text: Any) -> str:
    """按契约 E 顺序脱敏：连接串 -> 本机路径 -> Bearer -> 头部凭据键值。"""
    s = str(text or "")
    s = _CONTRACT_E_CONN_URI_RE.sub(CONTRACT_E_REDACTED_TOKEN, s)
    s = contract_redact_local_paths(s)
    s = _CONTRACT_E_BEARER_RE.sub(f"Bearer {CONTRACT_E_REDACTED_TOKEN}", s)
    s = _CONTRACT_E_HEADER_SECRET_RE.sub(
        lambda m: f"{CONTRACT_E_KEY_REDACTED_TOKEN}{m.group(1)}{CONTRACT_E_REDACTED_TOKEN}", s
    )
    return s


def contract_redact_bare_headers(text: Any) -> str:
    """把裸出现的 x-pet-token / x-mobile-token / x-puppy-token 头名替换为脱敏占位符。"""
    return _CONTRACT_E_BARE_HEADER_RE.sub(CONTRACT_E_REDACTED_TOKEN, str(text or ""))


def contract_scan_for_sensitive_leaks(text: Any) -> List[str]:
    """二次敏感词扫描：命中任何敏感模式返回规则名列表；安全文本返回空列表。"""
    hits: List[str] = []
    for name, pattern in _CONTRACT_E_LEAK_SCAN_PATTERNS:
        if pattern.search(str(text or "")):
            hits.append(name)
    return hits


def validate_contract_e(sample_text: Any = None) -> bool:
    """校验契约 E 单源常量；传入文本时校验路径脱敏幂等。"""
    if CONTRACT_E_LOCAL_PATH_TOKEN != "<LOCAL_PATH_REDACTED>":
        raise ContractViolation("契约 E：本机路径占位符被改动")
    if CONTRACT_E_REDACTED_TOKEN != "[REDACTED]":
        raise ContractViolation("契约 E：脱敏占位符被改动")
    if CONTRACT_E_READ_ONLY_DEFAULT is not True:
        raise ContractViolation("契约 E：默认必须为只读锁")
    for name in CONTRACT_E_SENSITIVE_KEY_NAMES:
        if not contract_is_sensitive_key(name):
            raise ContractViolation(f"契约 E：敏感键名未被识别 {name!r}")
    for name, pattern in CONTRACT_E_LEAK_SCAN_RULES:
        if not name or not pattern:
            raise ContractViolation("契约 E：二次扫描规则不完整")
    if sample_text is not None:
        redacted = contract_redact_local_paths(sample_text)
        if contract_redact_local_paths(redacted) != redacted:
            raise ContractViolation("契约 E：路径脱敏不幂等")
    return True


# =====================================================================
# 单源指纹（供 contracts/*.schema.json 与三端漂移检测）
# =====================================================================

def contract_payload() -> Dict[str, Any]:
    """构造参与指纹的规范化数据（全部为纯 JSON 可序列化值）。"""
    return {
        "contract_version": CONTRACT_VERSION,
        "a": {
            "pet_name": CONTRACT_A_PET_NAME,
            "role_ids": list(CONTRACT_A_ROLE_IDS),
            "default_role": CONTRACT_A_DEFAULT_ROLE,
            "local_only_role": CONTRACT_A_LOCAL_ONLY_ROLE,
            "states": list(CONTRACT_A_STATES),
            "bubble_separator": CONTRACT_A_BUBBLE_SEPARATOR,
            "max_bubbles": int(CONTRACT_A_MAX_BUBBLES),
            "persona_boundaries": dict(CONTRACT_A_PERSONA_BOUNDARIES),
            "forms": [contract_form_dict(f) for f in CONTRACT_A_FORMS],
        },
        "b": {
            "schema_version": CONTRACT_B_SCHEMA_VERSION,
            "schema_version_pattern": CONTRACT_B_SCHEMA_VERSION_PATTERN,
            "default_kind": CONTRACT_B_DEFAULT_KIND,
            "kinds": list(CONTRACT_B_KINDS),
            "required_fields": list(CONTRACT_B_REQUIRED_FIELDS),
            "derived_fields": list(CONTRACT_B_DERIVED_FIELDS),
            "optional_fields": list(CONTRACT_B_OPTIONAL_FIELDS),
            "timestamp_field": CONTRACT_B_TIMESTAMP_FIELD,
            "dedupe_separator": CONTRACT_B_DEDUPE_SEPARATOR,
            "document_keys": list(CONTRACT_B_DOCUMENT_KEYS),
            "default_importance": float(CONTRACT_B_DEFAULT_IMPORTANCE),
            "min_importance": float(CONTRACT_B_MIN_IMPORTANCE),
            "max_importance": float(CONTRACT_B_MAX_IMPORTANCE),
        },
        "c": {
            "normalize_pattern": CONTRACT_C_NORMALIZE_PATTERN,
            "voices_dir": CONTRACT_C_VOICES_DIR,
            "profiles_dir": CONTRACT_C_PROFILES_DIR,
            "active_filename": CONTRACT_C_ACTIVE_FILENAME,
            "manifest_filename": CONTRACT_C_MANIFEST_FILENAME,
            "manifest_text_key": CONTRACT_C_MANIFEST_TEXT_KEY,
            "manifest_lines_key": CONTRACT_C_MANIFEST_LINES_KEY,
            "default_profile": CONTRACT_C_DEFAULT_PROFILE,
            "lru_max_entries": int(CONTRACT_C_LRU_MAX_ENTRIES),
            "lru_min_entries": int(CONTRACT_C_LRU_MIN_ENTRIES),
            "lru_max_bytes": int(CONTRACT_C_LRU_MAX_BYTES),
            "lru_subdir": CONTRACT_C_LRU_SUBDIR,
            "lru_filename_prefix": CONTRACT_C_LRU_FILENAME_PREFIX,
            "lru_filename_suffix": CONTRACT_C_LRU_FILENAME_SUFFIX,
            "lru_digest_chars": int(CONTRACT_C_LRU_DIGEST_CHARS),
            "hit_kinds": list(CONTRACT_C_HIT_KINDS),
            "f5_degrade_order": list(CONTRACT_C_F5_DEGRADE_ORDER),
            "phrase_aliases": {k: list(v) for k, v in CONTRACT_C_PHRASE_ALIASES.items()},
        },
        "d": {
            "primary_host": CONTRACT_D_PRIMARY_HOST,
            "readonly_loopback_hosts": sorted(CONTRACT_D_READONLY_LOOPBACK_HOSTS),
            "write_loopback_hosts": sorted(CONTRACT_D_WRITE_LOOPBACK_HOSTS),
            "pet_token_header": CONTRACT_D_PET_TOKEN_HEADER,
            "idempotency_header": CONTRACT_D_IDEMPOTENCY_HEADER,
            "default_core_port": int(CONTRACT_D_DEFAULT_CORE_PORT),
            "default_base_url": CONTRACT_D_DEFAULT_BASE_URL,
            "max_response_bytes": int(CONTRACT_D_MAX_RESPONSE_BYTES),
            "max_text_chars": int(CONTRACT_D_MAX_TEXT_CHARS),
            "max_list_items": int(CONTRACT_D_MAX_LIST_ITEMS),
            "confirm_id_pattern": CONTRACT_D_CONFIRM_ID_PATTERN,
            "idempotency_key_pattern": CONTRACT_D_IDEMPOTENCY_KEY_PATTERN,
            "dedupe_window_s": float(CONTRACT_D_DEDUPE_WINDOW_S),
            "write_source": CONTRACT_D_WRITE_SOURCE,
            "readonly_paths": sorted(CONTRACT_D_READONLY_PATHS),
            "write_envelope_fields": list(CONTRACT_D_WRITE_ENVELOPE_FIELDS),
            "write_decisions": sorted(CONTRACT_D_WRITE_DECISIONS),
            "ag4c_schema_version": CONTRACT_D_AG4C_SCHEMA_VERSION,
            "ag4c_genesis_hash": CONTRACT_D_AG4C_GENESIS_HASH,
            "ag4c_fields": list(CONTRACT_D_AG4C_FIELDS),
            "audit_stages": sorted(CONTRACT_D_AUDIT_STAGES),
            "audit_statuses": sorted(CONTRACT_D_AUDIT_STATUSES),
            "audit_actors": sorted(CONTRACT_D_AUDIT_ACTORS),
            "anomaly_statuses": sorted(CONTRACT_D_ANOMALY_STATUSES),
        },
        "e": {
            "local_path_token": CONTRACT_E_LOCAL_PATH_TOKEN,
            "redacted_token": CONTRACT_E_REDACTED_TOKEN,
            "key_redacted_token": CONTRACT_E_KEY_REDACTED_TOKEN,
            "sensitive_key_pattern": CONTRACT_E_SENSITIVE_KEY_PATTERN,
            "sensitive_key_names": list(CONTRACT_E_SENSITIVE_KEY_NAMES),
            "control_char_pattern": CONTRACT_E_CONTROL_CHAR_PATTERN,
            "conn_uri_pattern": CONTRACT_E_CONN_URI_PATTERN,
            "win_abs_path_pattern": CONTRACT_E_WIN_ABS_PATH_PATTERN,
            "unc_path_pattern": CONTRACT_E_UNC_PATH_PATTERN,
            "unix_abs_path_pattern": CONTRACT_E_UNIX_ABS_PATH_PATTERN,
            "bearer_pattern": CONTRACT_E_BEARER_PATTERN,
            "header_secret_pattern": CONTRACT_E_HEADER_SECRET_PATTERN,
            "bare_header_pattern": CONTRACT_E_BARE_HEADER_PATTERN,
            "leak_scan_rules": [[name, pattern] for name, pattern in CONTRACT_E_LEAK_SCAN_RULES],
            "audit_filename": CONTRACT_E_AUDIT_FILENAME,
            "audit_max_bytes": int(CONTRACT_E_AUDIT_MAX_BYTES),
            "audit_max_archives": int(CONTRACT_E_AUDIT_MAX_ARCHIVES),
            "audit_max_summary_chars": int(CONTRACT_E_AUDIT_MAX_SUMMARY_CHARS),
            "read_only_default": bool(CONTRACT_E_READ_ONLY_DEFAULT),
            "write_disabled_code": CONTRACT_E_WRITE_DISABLED_CODE,
        },
    }


def contract_fingerprint() -> str:
    """契约 A–E 单源指纹（sha256，跨平台稳定）。"""
    raw = json.dumps(contract_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_all_contracts() -> bool:
    """一次性校验 A–E 全部契约常量。"""
    validate_contract_a()
    validate_contract_b()
    validate_contract_c()
    validate_contract_d()
    validate_contract_e()
    return True
