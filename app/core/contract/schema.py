"""AG-8：由契约 A–E 单源常量生成静态 JSON Schema（contracts/*.schema.json）。

刻意放在 `spec.py` 之外：Schema 生成器不进入单档版同步区块，
单档版只需常量与校验函数，避免把 JSON Schema 生成逻辑带进独立拷贝。
"""
from __future__ import annotations

from typing import Any, Dict

from app.core.contract.spec import (
    CONTRACT_A_BUBBLE_SEPARATOR,
    CONTRACT_A_DEFAULT_ROLE,
    CONTRACT_A_FORMS,
    CONTRACT_A_LOCAL_ONLY_ROLE,
    CONTRACT_A_MAX_BUBBLES,
    CONTRACT_A_PERSONA_BOUNDARIES,
    CONTRACT_A_PET_NAME,
    CONTRACT_A_ROLE_IDS,
    CONTRACT_A_STATES,
    CONTRACT_B_DEFAULT_IMPORTANCE,
    CONTRACT_B_DEFAULT_KIND,
    CONTRACT_B_DERIVED_FIELDS,
    CONTRACT_B_DOCUMENT_KEYS,
    CONTRACT_B_KINDS,
    CONTRACT_B_MAX_IMPORTANCE,
    CONTRACT_B_MIN_IMPORTANCE,
    CONTRACT_B_OPTIONAL_FIELDS,
    CONTRACT_B_REQUIRED_FIELDS,
    CONTRACT_B_SCHEMA_VERSION,
    CONTRACT_B_SCHEMA_VERSION_PATTERN,
    CONTRACT_B_TIMESTAMP_FIELD,
    CONTRACT_C_ACTIVE_FILENAME,
    CONTRACT_C_DEFAULT_PROFILE,
    CONTRACT_C_F5_DEGRADE_ORDER,
    CONTRACT_C_HIT_KINDS,
    CONTRACT_C_LRU_DIGEST_CHARS,
    CONTRACT_C_LRU_FILENAME_PREFIX,
    CONTRACT_C_LRU_FILENAME_SUFFIX,
    CONTRACT_C_LRU_MAX_BYTES,
    CONTRACT_C_LRU_MAX_ENTRIES,
    CONTRACT_C_LRU_MIN_ENTRIES,
    CONTRACT_C_LRU_SUBDIR,
    CONTRACT_C_MANIFEST_FILENAME,
    CONTRACT_C_MANIFEST_LINES_KEY,
    CONTRACT_C_MANIFEST_TEXT_KEY,
    CONTRACT_C_NORMALIZE_PATTERN,
    CONTRACT_C_PHRASE_ALIASES,
    CONTRACT_C_PROFILES_DIR,
    CONTRACT_C_VOICES_DIR,
    CONTRACT_D_AG4C_FIELDS,
    CONTRACT_D_AG4C_GENESIS_HASH,
    CONTRACT_D_AG4C_SCHEMA_VERSION,
    CONTRACT_D_ANOMALY_STATUSES,
    CONTRACT_D_AUDIT_ACTORS,
    CONTRACT_D_AUDIT_STAGES,
    CONTRACT_D_AUDIT_STATUSES,
    CONTRACT_D_CONFIRM_ID_PATTERN,
    CONTRACT_D_DEDUPE_WINDOW_S,
    CONTRACT_D_DEFAULT_BASE_URL,
    CONTRACT_D_DEFAULT_CORE_PORT,
    CONTRACT_D_IDEMPOTENCY_HEADER,
    CONTRACT_D_IDEMPOTENCY_KEY_PATTERN,
    CONTRACT_D_MAX_LIST_ITEMS,
    CONTRACT_D_MAX_RESPONSE_BYTES,
    CONTRACT_D_MAX_TEXT_CHARS,
    CONTRACT_D_PET_TOKEN_HEADER,
    CONTRACT_D_PRIMARY_HOST,
    CONTRACT_D_READONLY_LOOPBACK_HOSTS,
    CONTRACT_D_READONLY_PATHS,
    CONTRACT_D_WRITE_DECISIONS,
    CONTRACT_D_WRITE_ENVELOPE_FIELDS,
    CONTRACT_D_WRITE_LOOPBACK_HOSTS,
    CONTRACT_D_WRITE_SOURCE,
    CONTRACT_E_AUDIT_FILENAME,
    CONTRACT_E_AUDIT_MAX_ARCHIVES,
    CONTRACT_E_AUDIT_MAX_BYTES,
    CONTRACT_E_AUDIT_MAX_SUMMARY_CHARS,
    CONTRACT_E_BARE_HEADER_PATTERN,
    CONTRACT_E_BEARER_PATTERN,
    CONTRACT_E_CONN_URI_PATTERN,
    CONTRACT_E_CONTROL_CHAR_PATTERN,
    CONTRACT_E_HEADER_SECRET_PATTERN,
    CONTRACT_E_KEY_REDACTED_TOKEN,
    CONTRACT_E_LEAK_SCAN_RULES,
    CONTRACT_E_LOCAL_PATH_TOKEN,
    CONTRACT_E_READ_ONLY_DEFAULT,
    CONTRACT_E_REDACTED_TOKEN,
    CONTRACT_E_SENSITIVE_KEY_NAMES,
    CONTRACT_E_SENSITIVE_KEY_PATTERN,
    CONTRACT_E_UNC_PATH_PATTERN,
    CONTRACT_E_UNIX_ABS_PATH_PATTERN,
    CONTRACT_E_WIN_ABS_PATH_PATTERN,
    CONTRACT_E_WRITE_DISABLED_CODE,
    CONTRACT_VERSION,
    contract_fingerprint,
    contract_form_dict,
    contract_payload,
)


def _common() -> Dict[str, Any]:
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "x-contract-version": CONTRACT_VERSION,
        "x-contract-fingerprint": contract_fingerprint(),
        "x-contract-payload": contract_payload(),
    }


def _schema_a() -> Dict[str, Any]:
    doc = _common()
    doc.update({
        "$id": "contract_a.schema.json",
        "title": "Contract A · 身份与形态",
        "description": "小狗千逐角色元数据（时迁 / 玖曦 / 妙然）、皮肤状态枚举与人格边界铁律。",
        "type": "object",
        "required": [
            "pet_name", "role_ids", "default_role", "local_only_role",
            "states", "bubble_separator", "max_bubbles", "persona_boundaries", "forms",
        ],
        "properties": {
            "pet_name": {"type": "string", "const": CONTRACT_A_PET_NAME},
            "role_ids": {"type": "array", "items": {"type": "string", "enum": list(CONTRACT_A_ROLE_IDS)}},
            "default_role": {"type": "string", "enum": list(CONTRACT_A_ROLE_IDS)},
            "local_only_role": {"type": "string", "enum": list(CONTRACT_A_ROLE_IDS)},
            "states": {"type": "array", "items": {"type": "string", "enum": list(CONTRACT_A_STATES)}},
            "bubble_separator": {"type": "string", "const": CONTRACT_A_BUBBLE_SEPARATOR},
            "max_bubbles": {"type": "integer", "const": int(CONTRACT_A_MAX_BUBBLES)},
            "persona_boundaries": {
                "type": "object",
                "required": sorted(CONTRACT_A_PERSONA_BOUNDARIES),
                "properties": {
                    key: {"const": value} for key, value in CONTRACT_A_PERSONA_BOUNDARIES.items()
                },
            },
            "forms": {
                "type": "array",
                "minItems": len(CONTRACT_A_FORMS),
                "items": {
                    "type": "object",
                    "required": [
                        "role_id", "display_name", "tier", "cloud_allowed",
                        "allowed_tools", "allowed_skills", "write_scope",
                        "memory", "max_reply_chars",
                    ],
                    "properties": {
                        "role_id": {"type": "string", "enum": list(CONTRACT_A_ROLE_IDS)},
                        "display_name": {"type": "string", "minLength": 1},
                        "tier": {"type": "string", "enum": ["local", "cloud"]},
                        "cloud_allowed": {"type": "boolean"},
                        "allowed_tools": {"type": "array", "items": {"type": "string"}},
                        "allowed_skills": {"type": "array", "items": {"type": "string"}},
                        "write_scope": {"type": "array", "items": {"type": "string"}},
                        "memory": {
                            "type": "object",
                            "required": ["allow_kinds", "topk", "max_items"],
                            "properties": {
                                "allow_kinds": {
                                    "type": "array",
                                    "items": {"type": "string", "enum": list(CONTRACT_B_KINDS)},
                                },
                                "topk": {"type": "integer", "minimum": 1},
                                "max_items": {"type": "integer", "minimum": 1},
                            },
                        },
                        "max_reply_chars": {"type": "integer", "minimum": 1},
                    },
                },
            },
        },
        "x-forms": [contract_form_dict(form) for form in CONTRACT_A_FORMS],
        "x-default-role": CONTRACT_A_DEFAULT_ROLE,
        "x-local-only-role": CONTRACT_A_LOCAL_ONLY_ROLE,
    })
    return doc


def _schema_b() -> Dict[str, Any]:
    doc = _common()
    doc.update({
        "$id": "contract_b.schema.json",
        "title": "Contract B · 记忆库 Schema",
        "description": (
            "外置 user_data/ 记忆文档与条目结构（对齐 personal_memories）；"
            "缺失 schema_version 时按 v1 宽容解析，合法版本号（v2 / v4.2 等）原样保留。"
        ),
        "type": "object",
        "required": ["schema_version", "items"],
        "properties": {
            "schema_version": {
                "type": "string",
                "pattern": CONTRACT_B_SCHEMA_VERSION_PATTERN,
                "default": CONTRACT_B_SCHEMA_VERSION,
            },
            "items": {"type": "array", "items": {"$ref": "#/definitions/memory_item"}},
        },
        "definitions": {
            "memory_item": {
                "type": "object",
                "required": list(CONTRACT_B_REQUIRED_FIELDS) + list(CONTRACT_B_DERIVED_FIELDS),
                "properties": {
                    "id": {"type": "string"},
                    "ts": {"type": "number"},
                    "ts_raw": {"type": "string"},
                    "topic": {"type": "string"},
                    "note": {"type": "string", "minLength": 1},
                    "kind": {"type": "string", "enum": list(CONTRACT_B_KINDS)},
                    "importance": {
                        "type": "number",
                        "minimum": float(CONTRACT_B_MIN_IMPORTANCE),
                        "maximum": float(CONTRACT_B_MAX_IMPORTANCE),
                        "default": float(CONTRACT_B_DEFAULT_IMPORTANCE),
                    },
                    "access_count": {"type": "integer", "minimum": 0},
                    "last_access_ts": {"type": "number"},
                    "last_access_ts_raw": {"type": "string"},
                    "dedupe_key": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "schema_version": {"type": "string", "pattern": CONTRACT_B_SCHEMA_VERSION_PATTERN},
                },
                "additionalProperties": True,
            },
        },
        "x-required-fields": list(CONTRACT_B_REQUIRED_FIELDS),
        "x-derived-fields": list(CONTRACT_B_DERIVED_FIELDS),
        "x-optional-fields": list(CONTRACT_B_OPTIONAL_FIELDS),
        "x-timestamp-field": CONTRACT_B_TIMESTAMP_FIELD,
        "x-default-kind": CONTRACT_B_DEFAULT_KIND,
        "x-document-keys": list(CONTRACT_B_DOCUMENT_KEYS),
    })
    return doc


def _schema_c() -> Dict[str, Any]:
    doc = _common()
    doc.update({
        "$id": "contract_c.schema.json",
        "title": "Contract C · 语音与缓存策略",
        "description": "高频短句归一化、台词键名约定、外置 WAV LRU 缓存与真实降级链路。",
        "type": "object",
        "required": [
            "normalize_pattern", "voices_dir", "profiles_dir", "active_filename",
            "manifest_filename", "manifest_text_key", "manifest_lines_key",
            "default_profile", "lru", "hit_kinds", "f5_degrade_order", "phrase_aliases",
        ],
        "properties": {
            "normalize_pattern": {"type": "string", "const": CONTRACT_C_NORMALIZE_PATTERN},
            "voices_dir": {"type": "string", "const": CONTRACT_C_VOICES_DIR},
            "profiles_dir": {"type": "string", "const": CONTRACT_C_PROFILES_DIR},
            "active_filename": {"type": "string", "const": CONTRACT_C_ACTIVE_FILENAME},
            "manifest_filename": {"type": "string", "const": CONTRACT_C_MANIFEST_FILENAME},
            "manifest_text_key": {"type": "string", "const": CONTRACT_C_MANIFEST_TEXT_KEY},
            "manifest_lines_key": {"type": "string", "const": CONTRACT_C_MANIFEST_LINES_KEY},
            "default_profile": {"type": "string", "const": CONTRACT_C_DEFAULT_PROFILE},
            "lru": {
                "type": "object",
                "required": [
                    "max_entries", "min_entries", "max_bytes", "subdir",
                    "filename_prefix", "filename_suffix", "digest_chars",
                ],
                "properties": {
                    "max_entries": {"type": "integer", "const": int(CONTRACT_C_LRU_MAX_ENTRIES)},
                    "min_entries": {"type": "integer", "const": int(CONTRACT_C_LRU_MIN_ENTRIES)},
                    "max_bytes": {"type": "integer", "const": int(CONTRACT_C_LRU_MAX_BYTES)},
                    "subdir": {"type": "string", "const": CONTRACT_C_LRU_SUBDIR},
                    "filename_prefix": {"type": "string", "const": CONTRACT_C_LRU_FILENAME_PREFIX},
                    "filename_suffix": {"type": "string", "const": CONTRACT_C_LRU_FILENAME_SUFFIX},
                    "digest_chars": {"type": "integer", "const": int(CONTRACT_C_LRU_DIGEST_CHARS)},
                },
            },
            "hit_kinds": {"type": "array", "items": {"type": "string", "enum": list(CONTRACT_C_HIT_KINDS)}},
            "f5_degrade_order": {
                "type": "array",
                "minItems": len(CONTRACT_C_F5_DEGRADE_ORDER),
                "items": {"type": "string", "enum": list(CONTRACT_C_F5_DEGRADE_ORDER)},
            },
            "phrase_aliases": {
                "type": "object",
                "additionalProperties": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
        },
        "x-phrase-aliases": {key: list(val) for key, val in CONTRACT_C_PHRASE_ALIASES.items()},
    })
    return doc


def _schema_d() -> Dict[str, Any]:
    doc = _common()
    doc.update({
        "$id": "contract_d.schema.json",
        "title": "Contract D · 本地桥接信封",
        "description": "127.0.0.1 回环 + X-Pet-Token、AG-4b 写操作信封、ag4c.v1 审计字段枚举与桥接上限。",
        "type": "object",
        "required": [
            "primary_host", "pet_token_header", "idempotency_header", "default_base_url",
            "readonly_paths", "write_envelope_fields", "write_decisions",
            "audit_schema_version", "audit_fields", "audit_stages", "audit_statuses", "audit_actors",
        ],
        "properties": {
            "primary_host": {"type": "string", "const": CONTRACT_D_PRIMARY_HOST},
            "readonly_loopback_hosts": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_READONLY_LOOPBACK_HOSTS)},
            },
            "write_loopback_hosts": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_WRITE_LOOPBACK_HOSTS)},
            },
            "pet_token_header": {"type": "string", "const": CONTRACT_D_PET_TOKEN_HEADER},
            "idempotency_header": {"type": "string", "const": CONTRACT_D_IDEMPOTENCY_HEADER},
            "default_core_port": {"type": "integer", "const": int(CONTRACT_D_DEFAULT_CORE_PORT)},
            "default_base_url": {"type": "string", "const": CONTRACT_D_DEFAULT_BASE_URL},
            "max_response_bytes": {"type": "integer", "const": int(CONTRACT_D_MAX_RESPONSE_BYTES)},
            "max_text_chars": {"type": "integer", "const": int(CONTRACT_D_MAX_TEXT_CHARS)},
            "max_list_items": {"type": "integer", "const": int(CONTRACT_D_MAX_LIST_ITEMS)},
            "confirm_id_pattern": {"type": "string", "const": CONTRACT_D_CONFIRM_ID_PATTERN},
            "idempotency_key_pattern": {"type": "string", "const": CONTRACT_D_IDEMPOTENCY_KEY_PATTERN},
            "dedupe_window_s": {"type": "number", "const": float(CONTRACT_D_DEDUPE_WINDOW_S)},
            "write_source": {"type": "string", "const": CONTRACT_D_WRITE_SOURCE},
            "readonly_paths": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_READONLY_PATHS)},
            },
            "write_envelope_fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(CONTRACT_D_WRITE_ENVELOPE_FIELDS)},
            },
            "write_decisions": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_WRITE_DECISIONS)},
            },
            "audit_schema_version": {"type": "string", "const": CONTRACT_D_AG4C_SCHEMA_VERSION},
            "audit_genesis_hash": {"type": "string", "const": CONTRACT_D_AG4C_GENESIS_HASH},
            "audit_fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(CONTRACT_D_AG4C_FIELDS)},
            },
            "audit_stages": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_AUDIT_STAGES)},
            },
            "audit_statuses": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_AUDIT_STATUSES)},
            },
            "audit_actors": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_AUDIT_ACTORS)},
            },
            "anomaly_statuses": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(CONTRACT_D_ANOMALY_STATUSES)},
            },
        },
    })
    return doc


def _schema_e() -> Dict[str, Any]:
    doc = _common()
    doc.update({
        "$id": "contract_e.schema.json",
        "title": "Contract E · 安全与脱敏边界",
        "description": (
            "统一敏感键名黑名单、本机路径脱敏占位符、AG-4c 全部脱敏与二次扫描规则、"
            "审计文件轮转常量与默认只读锁语义（仅常量，不触碰 safety.py）。"
        ),
        "type": "object",
        "required": [
            "local_path_token", "redacted_token", "key_redacted_token",
            "sensitive_key_pattern", "sensitive_keys", "leak_scan_rules",
            "audit_filename", "read_only_default",
        ],
        "properties": {
            "local_path_token": {"type": "string", "const": CONTRACT_E_LOCAL_PATH_TOKEN},
            "redacted_token": {"type": "string", "const": CONTRACT_E_REDACTED_TOKEN},
            "key_redacted_token": {"type": "string", "const": CONTRACT_E_KEY_REDACTED_TOKEN},
            "sensitive_key_pattern": {"type": "string", "const": CONTRACT_E_SENSITIVE_KEY_PATTERN},
            "sensitive_keys": {
                "type": "array",
                "items": {"type": "string", "enum": list(CONTRACT_E_SENSITIVE_KEY_NAMES)},
            },
            "control_char_pattern": {"type": "string", "const": CONTRACT_E_CONTROL_CHAR_PATTERN},
            "conn_uri_pattern": {"type": "string", "const": CONTRACT_E_CONN_URI_PATTERN},
            "win_abs_path_pattern": {"type": "string", "const": CONTRACT_E_WIN_ABS_PATH_PATTERN},
            "unc_path_pattern": {"type": "string", "const": CONTRACT_E_UNC_PATH_PATTERN},
            "unix_abs_path_pattern": {"type": "string", "const": CONTRACT_E_UNIX_ABS_PATH_PATTERN},
            "bearer_pattern": {"type": "string", "const": CONTRACT_E_BEARER_PATTERN},
            "header_secret_pattern": {"type": "string", "const": CONTRACT_E_HEADER_SECRET_PATTERN},
            "bare_header_pattern": {"type": "string", "const": CONTRACT_E_BARE_HEADER_PATTERN},
            "leak_scan_rules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "pattern"],
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "pattern": {"type": "string", "minLength": 1},
                    },
                },
            },
            "audit_filename": {"type": "string", "const": CONTRACT_E_AUDIT_FILENAME},
            "audit_max_bytes": {"type": "integer", "const": int(CONTRACT_E_AUDIT_MAX_BYTES)},
            "audit_max_archives": {"type": "integer", "const": int(CONTRACT_E_AUDIT_MAX_ARCHIVES)},
            "audit_max_summary_chars": {
                "type": "integer",
                "const": int(CONTRACT_E_AUDIT_MAX_SUMMARY_CHARS),
            },
            "read_only_default": {"type": "boolean", "const": CONTRACT_E_READ_ONLY_DEFAULT},
            "write_disabled_code": {"type": "string", "const": CONTRACT_E_WRITE_DISABLED_CODE},
        },
        "x-leak-scan-rules": [
            {"name": name, "pattern": pattern} for name, pattern in CONTRACT_E_LEAK_SCAN_RULES
        ],
    })
    return doc


def contract_schema_documents() -> Dict[str, Dict[str, Any]]:
    """生成 contracts/contract_a..e.schema.json 的完整内容（确定性）。"""
    return {
        "contract_a.schema.json": _schema_a(),
        "contract_b.schema.json": _schema_b(),
        "contract_c.schema.json": _schema_c(),
        "contract_d.schema.json": _schema_d(),
        "contract_e.schema.json": _schema_e(),
    }
