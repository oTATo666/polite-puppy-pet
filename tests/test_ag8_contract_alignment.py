# -*- coding: utf-8 -*-
"""AG-8 专项测试：契约 A–E 三端单源一致性、旧版记忆宽容加载、单档版零依赖、漂移检测与同步加固。"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.contract import (
    CONTRACT_A_DEFAULT_ROLE,
    CONTRACT_A_FORMS,
    CONTRACT_A_LOCAL_ONLY_ROLE,
    CONTRACT_A_ROLE_IDS,
    CONTRACT_A_STATES,
    CONTRACT_B_SCHEMA_VERSION,
    CONTRACT_B_TIMESTAMP_FIELD,
    CONTRACT_C_F5_DEGRADE_ORDER,
    CONTRACT_C_LRU_SUBDIR,
    CONTRACT_D_AG4C_SCHEMA_VERSION,
    CONTRACT_D_DEFAULT_BASE_URL,
    CONTRACT_D_MAX_TEXT_CHARS,
    CONTRACT_D_PET_TOKEN_HEADER,
    CONTRACT_E_LOCAL_PATH_TOKEN,
    CONTRACT_E_REDACTED_TOKEN,
    CONTRACT_E_SENSITIVE_KEY_NAMES,
    CONTRACT_VERSION,
    ContractViolation,
    contract_fingerprint,
    contract_is_sensitive_key,
    contract_load_memory_file,
    contract_memory_dedupe_key,
    contract_normalize_memory_record,
    contract_payload,
    contract_redact_local_paths,
    contract_schema_documents,
    validate_all_contracts,
    validate_contract_a,
    validate_contract_b,
    validate_contract_c,
    validate_contract_d,
    validate_contract_e,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "sync_single_file_core.py"
CONTRACTS_DIR = REPO_ROOT / "contracts"
START_MARK = "# >>> CONTRACT_SYNC_START"
END_MARK = "# <<< CONTRACT_SYNC_END"
_START_RE = re.compile(r"^# >>> CONTRACT_SYNC_START[^\r\n]*\r?\n", re.MULTILINE)
_END_RE = re.compile(r"^# <<< CONTRACT_SYNC_END[^\r\n]*\r?\n", re.MULTILINE)

CORE_TEMPLATE = """# -*- coding: utf-8 -*-
\"\"\"测试用单档版核心骨架（仅用于 AG-8 同步验证）。\"\"\"


def main() -> str:
    return "单档版业务逻辑保持原样"


# >>> CONTRACT_SYNC_START
# <<< CONTRACT_SYNC_END
"""


def _run_script(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _make_core(tmp_path: Path, *, template: str = CORE_TEMPLATE, name: str = "小狗核心.py") -> Path:
    core = tmp_path / name
    core.write_text(template, encoding="utf-8", newline="\n")
    return core


def _extract_block(core: Path) -> str:
    text = core.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    start = _START_RE.search(text)
    end = _END_RE.search(text, pos=start.end()) if start else None
    assert start is not None and end is not None, "核心文件缺少 CONTRACT_SYNC 起止标记"
    return text[start.end():end.start()]


# ---------------- 1. 三端一致性：仓库单源 / 静态 Schema / 单档版标定区块 ----------------

def test_01_contract_three_way_consistency(tmp_path):
    validate_all_contracts()
    assert CONTRACT_VERSION == "ag8.v2"

    docs = contract_schema_documents()
    assert sorted(docs) == [
        "contract_a.schema.json",
        "contract_b.schema.json",
        "contract_c.schema.json",
        "contract_d.schema.json",
        "contract_e.schema.json",
    ]
    for name, expected in docs.items():
        on_disk = json.loads((CONTRACTS_DIR / name).read_text(encoding="utf-8"))
        assert on_disk == expected, f"{name} 与契约单源不一致"
        assert on_disk["x-contract-version"] == CONTRACT_VERSION
        assert on_disk["x-contract-fingerprint"] == contract_fingerprint()
        assert on_disk["x-contract-payload"] == contract_payload()

    # 静态 Schema 关键枚举 / 脱敏规则
    schema_a = docs["contract_a.schema.json"]
    assert schema_a["properties"]["role_ids"]["items"]["enum"] == list(CONTRACT_A_ROLE_IDS)
    assert schema_a["properties"]["states"]["items"]["enum"] == list(CONTRACT_A_STATES)
    assert schema_a["properties"]["default_role"]["enum"] == list(CONTRACT_A_ROLE_IDS)
    assert schema_a["x-default-role"] == CONTRACT_A_DEFAULT_ROLE == "academy"
    assert schema_a["x-local-only-role"] == CONTRACT_A_LOCAL_ONLY_ROLE == "slugger"

    schema_b = docs["contract_b.schema.json"]
    assert schema_b["x-timestamp-field"] == CONTRACT_B_TIMESTAMP_FIELD == "ts"
    assert schema_b["definitions"]["memory_item"]["properties"]["kind"]["enum"]

    schema_c = docs["contract_c.schema.json"]
    assert schema_c["properties"]["f5_degrade_order"]["items"]["enum"] == list(CONTRACT_C_F5_DEGRADE_ORDER)
    assert schema_c["properties"]["lru"]["properties"]["subdir"]["const"] == CONTRACT_C_LRU_SUBDIR

    schema_d = docs["contract_d.schema.json"]
    assert schema_d["properties"]["pet_token_header"]["const"] == CONTRACT_D_PET_TOKEN_HEADER
    assert schema_d["properties"]["audit_schema_version"]["const"] == CONTRACT_D_AG4C_SCHEMA_VERSION
    assert schema_d["properties"]["default_base_url"]["const"] == CONTRACT_D_DEFAULT_BASE_URL

    schema_e = docs["contract_e.schema.json"]
    assert schema_e["properties"]["local_path_token"]["const"] == CONTRACT_E_LOCAL_PATH_TOKEN
    assert schema_e["properties"]["redacted_token"]["const"] == CONTRACT_E_REDACTED_TOKEN
    assert schema_e["properties"]["sensitive_keys"]["items"]["enum"] == list(CONTRACT_E_SENSITIVE_KEY_NAMES)
    assert len(schema_e["x-leak-scan-rules"]) == 8

    # 单档版标定区块：同步后与单源逐字一致，且执行结果 100% 一致
    core = _make_core(tmp_path)
    synced = _run_script("--sync", "--core-file", str(core))
    assert synced.returncode == 0, synced.stdout + synced.stderr

    block = _extract_block(core)
    namespace: dict = {}
    exec(compile(ast.parse(block), "<AG8_BLOCK>", "exec"), namespace)  # noqa: S102
    assert namespace["CONTRACT_VERSION"] == CONTRACT_VERSION
    assert namespace["contract_fingerprint"]() == contract_fingerprint()
    assert namespace["contract_payload"]() == contract_payload()
    assert list(namespace["CONTRACT_A_ROLE_IDS"]) == list(CONTRACT_A_ROLE_IDS)
    assert namespace["CONTRACT_A_STATES"] == CONTRACT_A_STATES
    assert namespace["CONTRACT_D_AG4C_SCHEMA_VERSION"] == CONTRACT_D_AG4C_SCHEMA_VERSION
    assert namespace["CONTRACT_E_LOCAL_PATH_TOKEN"] == CONTRACT_E_LOCAL_PATH_TOKEN
    assert namespace["CONTRACT_C_F5_DEGRADE_ORDER"] == CONTRACT_C_F5_DEGRADE_ORDER
    assert namespace["validate_all_contracts"]() is True

    checked = _run_script("--check", "--core-file", str(core))
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "RESULT: OK" in checked.stdout


# ---------------- 2. 旧版 user_data/ 向后兼容：宽容加载 + 原文件零改写 ----------------

def test_02_legacy_memory_backward_compat_without_rewrite(tmp_path):
    legacy_v29 = tmp_path / "memory_v29.json"
    legacy_v29.write_text(
        json.dumps(
            {
                "memories": [
                    {
                        "id": "m1",
                        "type": "user_pref",
                        "note": "喜欢喝温水",
                        "topic": "饮食偏好",
                        "ts": "2025-11-01T09:00:00Z",
                        "access_count": 3,
                        "last_access_ts": 1730419200.0,
                        "importance": 0.8,
                    },
                    {
                        "id": "m2",
                        "kind": "episode",
                        "text": "第一次一起看日落",
                        "ts": 1730473000.0,
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    legacy_v42 = tmp_path / "memory_v42.json"
    legacy_v42.write_text(
        json.dumps(
            {
                "schema_version": "v4.2",
                "items": [
                    {"kind": "constraint", "content": "不要催太紧", "created_at": "2025-12-01T08:00:00Z"},
                    {"note": "   ", "kind": "fact"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    names_before = sorted(p.name for p in tmp_path.iterdir())

    items_29, skipped_29, warnings_29 = contract_load_memory_file(legacy_v29)
    assert skipped_29 == 0
    assert len(items_29) == 2
    assert any("缺少 schema_version" in w for w in warnings_29)
    # 缺失 schema_version 默认 v1
    assert all(item["schema_version"] == CONTRACT_B_SCHEMA_VERSION == "v1" for item in items_29)
    # 真实 personal_memories 字段不得被静默丢弃
    first = items_29[0]
    assert first["topic"] == "饮食偏好"
    assert first["access_count"] == 3
    assert first["last_access_ts"] == 1730419200.0
    assert first["kind"] == "user_pref"
    assert first["importance"] == 0.8
    # 非数值 ts 保留原值，不静默丢弃
    assert first["ts"] == 0.0 and first["ts_raw"] == "2025-11-01T09:00:00Z"
    # 数值 ts 原样保留
    assert items_29[1]["ts"] == 1730473000.0
    assert "ts_raw" not in items_29[1]

    items_42, skipped_42, warnings_42 = contract_load_memory_file(legacy_v42)
    # 合法未来版本号原样保留，不再被强制回落 v1
    assert items_42[0]["schema_version"] == "v4.2"
    # 空正文条目不再被静默吞掉：计入 skipped 并给出 warning
    assert skipped_42 == 1
    assert any("第 1 条已跳过" in w for w in warnings_42)

    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    assert after == before, "宽容加载不得原地改写既有用户数据"
    assert sorted(p.name for p in tmp_path.iterdir()) == names_before

    # 损坏 JSON / IO 错误统一封装为 ContractViolation
    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ContractViolation):
        contract_load_memory_file(broken)
    with pytest.raises(ContractViolation):
        contract_load_memory_file(tmp_path / "missing.json")

    # 去重键稳定且大小写/空白不敏感
    assert contract_normalize_memory_record({"kind": "fact", "note": "  Hello   World "})["dedupe_key"] == (
        contract_normalize_memory_record({"kind": "FACT", "note": "hello world"})["dedupe_key"]
    )
    assert contract_memory_dedupe_key("fact", "hello world") == contract_memory_dedupe_key("FACT", " hello  world ")


# ---------------- 3. 单档版零依赖：仅标准库、可独立解析与执行 ----------------

def test_03_single_file_block_stdlib_only_and_runnable(tmp_path):
    core = _make_core(tmp_path)
    result = _run_script("--sync", "--core-file", str(core))
    assert result.returncode == 0, result.stdout + result.stderr

    block = _extract_block(core)
    tree = ast.parse(block)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "区块禁止相对导入"
            imported.add((node.module or "").split(".", 1)[0])
    assert imported <= {"dataclasses", "typing", "json", "re", "hashlib", "types"}

    namespace: dict = {}
    exec(compile(tree, "<AG8_BLOCK>", "exec"), namespace)  # noqa: S102
    assert namespace["validate_contract_a"]({"role_id": "academy"}) is True
    assert namespace["validate_contract_b"]() is True
    assert namespace["validate_contract_c"]() is True
    assert namespace["validate_contract_d"]() is True
    assert namespace["validate_contract_e"]() is True
    assert namespace["contract_redact_local_paths"](r"C:\Users\alice\secret.txt") == CONTRACT_E_LOCAL_PATH_TOKEN
    assert namespace["contract_normalize_phrase"]("  「好的」！！  ") == "好的"

    # 区块不得携带文件读取与 Schema 生成器（保持「绝不读写用户数据」承诺）
    assert "contract_load_memory_file" not in block
    assert "contract_schema_documents" not in block
    assert "open(" not in block

    # 单档版原有业务逻辑保持不变
    assert "def main() -> str:" in core.read_text(encoding="utf-8")


# ---------------- 4. 漂移检测：一致返回 0 / 篡改返回非 0 / 未检出清晰汇报 ----------------

def test_04_drift_detection_and_missing_core_report(tmp_path):
    core = _make_core(tmp_path)
    assert _run_script("--sync", "--core-file", str(core)).returncode == 0

    ok = _run_script("--check", "--core-file", str(core))
    assert ok.returncode == 0, ok.stdout + ok.stderr

    tampered = core.read_text(encoding="utf-8").replace(
        f'CONTRACT_VERSION = "{CONTRACT_VERSION}"', 'CONTRACT_VERSION = "ag8.v0"'
    )
    core.write_text(tampered, encoding="utf-8", newline="\n")
    drift = _run_script("--check", "--core-file", str(core))
    assert drift.returncode != 0
    assert "[DRIFT]" in drift.stdout
    assert "ag8.v0" in drift.stdout

    missing = _run_script("--check", "--core-file", str(tmp_path / "not_checked_out.py"))
    assert missing.returncode == 0
    assert "NOT_FOUND" in missing.stdout
    assert "未检出单档版" in missing.stdout

    # 仓库默认路径下未检出单档版时也必须返回 0
    default_check = _run_script("--check")
    assert default_check.returncode == 0, default_check.stdout + default_check.stderr
    assert "RESULT: OK" in default_check.stdout

    # 磁盘上存在多余的未知 Schema 时必须判漂移
    contracts_copy = tmp_path / "contracts"
    contracts_copy.mkdir()
    for src in CONTRACTS_DIR.glob("contract_*.schema.json"):
        (contracts_copy / src.name).write_bytes(src.read_bytes())
    (contracts_copy / "contract_z.schema.json").write_text("{}", encoding="utf-8")
    extra = _run_script("--check", "--contracts-dir", str(contracts_copy))
    assert extra.returncode != 0
    assert "未知的静态 Schema" in extra.stdout


# ---------------- 5. 同步加固：拒绝无标记追加 / 区块外零改动 / 换行保留 / 冲突检测 ----------------

def test_05_sync_hardening_refuses_append_and_preserves_outside_bytes(tmp_path):
    # 5.1 缺少标记：拒绝静默追加，文件保持原样
    no_marker = _make_core(tmp_path, template="# -*- coding: utf-8 -*-\n\n\ndef main() -> str:\n    return \"ok\"\n")
    raw_before = no_marker.read_bytes()
    refused = _run_script("--sync", "--core-file", str(no_marker))
    assert refused.returncode == 2
    assert "拒绝静默追加" in refused.stdout
    assert no_marker.read_bytes() == raw_before

    # 5.2 CRLF + BOM：区块外字节零改动、换行与 BOM 保留、备份以 .bak 结尾
    crlf_core = tmp_path / "小狗核心_crlf.py"
    crlf_text = (
        "# -*- coding: utf-8 -*-\r\n"
        '"""CRLF 核心骨架。"""\r\n\r\n'
        'def main() -> str:\r\n    return "业务逻辑原样"\r\n\r\n'
        "# >>> CONTRACT_SYNC_START\r\n"
        "# <<< CONTRACT_SYNC_END\r\n"
    )
    crlf_bytes = b"\xef\xbb\xbf" + crlf_text.encode("utf-8")
    crlf_core.write_bytes(crlf_bytes)
    synced = _run_script("--sync", "--core-file", str(crlf_core))
    assert synced.returncode == 0, synced.stdout + synced.stderr

    after = crlf_core.read_bytes()
    assert after.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in after
    assert after.count(b"\n") == after.count(b"\r\n"), "必须保留原文件 CRLF 换行"
    prefix = crlf_bytes[:crlf_bytes.index(b"# >>> CONTRACT_SYNC_START")]
    suffix = crlf_bytes[crlf_bytes.index(b"# <<< CONTRACT_SYNC_END"):]
    body = after[len(b"\xef\xbb\xbf"):]
    assert body.startswith(prefix[3:]), "区块外前缀字节被改动"
    assert body.endswith(suffix), "区块外后缀字节被改动"
    assert b'def main() -> str:' in after
    backups = [p for p in tmp_path.glob("小狗核心_crlf.py.ag8-*.bak")]
    assert backups, "同步前必须生成备份"
    assert all(p.suffix == ".bak" for p in backups)

    # 5.3 同名符号冲突：区块会覆盖核心已有定义时必须拒绝
    conflict_template = (
        "# -*- coding: utf-8 -*-\n"
        'CONTRACT_VERSION = "legacy-core"\n\n\n'
        "def main() -> str:\n    return \"ok\"\n\n\n"
        "# >>> CONTRACT_SYNC_START\n"
        "# <<< CONTRACT_SYNC_END\n"
    )
    conflict_core = _make_core(tmp_path, template=conflict_template, name="小狗核心_conflict.py")
    conflict_before = conflict_core.read_bytes()
    conflicted = _run_script("--sync", "--core-file", str(conflict_core))
    assert conflicted.returncode == 1
    assert "同名符号冲突" in conflicted.stdout
    assert conflict_core.read_bytes() == conflict_before


# ---------------- 6. 仓库模块单源收口 + 独立扩展包自包含 ----------------

def test_06_repo_modules_reference_single_source_and_addon_stays_standalone():
    from app.core import contract as single
    from app.pet_shell import chat_engine, promise_write, voice_player
    from app.promise_bridge import audit_log, contract as readonly_contract, reconciler

    # 契约 C：语音
    assert voice_player.HIGH_FREQ_PHRASE_ALIASES is single.CONTRACT_C_PHRASE_ALIASES
    assert voice_player.DEFAULT_LRU_MAX_ENTRIES == single.CONTRACT_C_LRU_MAX_ENTRIES
    assert voice_player.F5_DEGRADE_ORDER == single.CONTRACT_C_F5_DEGRADE_ORDER
    assert voice_player.normalize_phrase("  「好的」！！  ") == "好的"

    # 契约 D/E：审计、对账、写信封、只读契约
    assert audit_log.SCHEMA_VERSION == CONTRACT_D_AG4C_SCHEMA_VERSION
    assert audit_log.GENESIS_HASH == single.CONTRACT_D_AG4C_GENESIS_HASH
    assert audit_log.AUDIT_FILENAME == single.CONTRACT_E_AUDIT_FILENAME
    assert audit_log.DEFAULT_MAX_BYTES == single.CONTRACT_E_AUDIT_MAX_BYTES
    assert audit_log.DEFAULT_MAX_ARCHIVES == single.CONTRACT_E_AUDIT_MAX_ARCHIVES
    assert audit_log.MAX_SUMMARY_CHARS == single.CONTRACT_E_AUDIT_MAX_SUMMARY_CHARS
    assert audit_log.LOCAL_PATH_TOKEN == CONTRACT_E_LOCAL_PATH_TOKEN
    assert audit_log.ALLOWED_STAGES == single.CONTRACT_D_AUDIT_STAGES
    assert audit_log.ANOMALY_STATUSES == single.CONTRACT_D_ANOMALY_STATUSES
    assert audit_log.scan_for_sensitive_leaks is single.contract_scan_for_sensitive_leaks

    assert reconciler.PROMISE_PET_TOKEN_HEADER == CONTRACT_D_PET_TOKEN_HEADER
    assert reconciler.ALLOWED_LOOPBACK_HOSTS == single.CONTRACT_D_WRITE_LOOPBACK_HOSTS
    assert reconciler.MAX_RESPONSE_BYTES == single.CONTRACT_D_MAX_RESPONSE_BYTES

    assert promise_write.PROMISE_PET_TOKEN_HEADER == CONTRACT_D_PET_TOKEN_HEADER
    assert promise_write.ALLOWED_DECISIONS == single.CONTRACT_D_WRITE_DECISIONS
    assert promise_write.DEFAULT_CORE_URL == CONTRACT_D_DEFAULT_BASE_URL
    assert promise_write.MAX_REASON_CHARS == CONTRACT_D_MAX_TEXT_CHARS
    assert promise_write.DEFAULT_DEDUPE_WINDOW_S == single.CONTRACT_D_DEDUPE_WINDOW_S

    assert readonly_contract.ALLOWED_READONLY_PATHS == single.CONTRACT_D_READONLY_PATHS
    assert readonly_contract.MAX_TEXT_CHARS == CONTRACT_D_MAX_TEXT_CHARS
    assert readonly_contract.MAX_LIST_ITEMS == single.CONTRACT_D_MAX_LIST_ITEMS
    assert readonly_contract.MAX_RESPONSE_BYTES == single.CONTRACT_D_MAX_RESPONSE_BYTES

    # 契约 B：记忆读写模块收口落在 chat_engine.py
    assert chat_engine.MEMORY_SCHEMA_VERSION == CONTRACT_B_SCHEMA_VERSION
    assert chat_engine.MEMORY_TIMESTAMP_FIELD == CONTRACT_B_TIMESTAMP_FIELD
    assert chat_engine.DEFAULT_FORM == CONTRACT_A_DEFAULT_ROLE == "academy"
    assert chat_engine.LOCAL_ONLY_FORM == CONTRACT_A_LOCAL_ONLY_ROLE == "slugger"

    # 独立扩展包 addons/super_pack 绝不依赖 app.core.contract（脱离仓库仍可直接 import）
    addon_src = (REPO_ROOT / "addons" / "super_pack" / "memory_store.py").read_text(encoding="utf-8")
    assert "app.core.contract" not in addon_src
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path=[p for p in sys.path if 'repo' not in p.lower()];"
            " import memory_store; print('STANDALONE_OK', memory_store.DEFAULT_MAX_ITEMS)",
        ],
        cwd=str(REPO_ROOT / "addons" / "super_pack"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "STANDALONE_OK" in probe.stdout


# ---------------- 7. 契约 A 与 defaults/role_profiles.json 零双套数字 ----------------

def test_07_contract_a_mirrors_role_profiles_defaults():
    profiles = json.loads(
        (REPO_ROOT / "app" / "pet_shell" / "defaults" / "role_profiles.json").read_text(encoding="utf-8")
    )
    assert [form.role_id for form in CONTRACT_A_FORMS] == list(CONTRACT_A_ROLE_IDS)
    for form in CONTRACT_A_FORMS:
        raw = profiles[form.role_id]
        assert raw["name"] == form.display_name
        assert raw["tier"] == form.tier
        assert bool(raw["cloud_allowed"]) is form.cloud_allowed
        assert list(raw["allowed_tools"]) == list(form.allowed_tools)
        assert list(raw["allowed_skills"]) == list(form.allowed_skills)
        assert list(raw["write_scope"]) == list(form.write_scope)
        assert list(raw["memory"]["allow_kinds"]) == list(form.memory_allow_kinds)
        assert int(raw["memory"]["topk"]) == form.memory_topk
        assert int(raw["memory"]["max_items"]) == form.memory_max_items
        assert int(raw["max_reply_chars"]) == form.max_reply_chars

    assert CONTRACT_A_DEFAULT_ROLE == "academy"
    assert CONTRACT_A_STATES == ("idle", "working")
    assert profiles["slugger"]["cloud_allowed"] is False


# ---------------- 8. 校验器必须拒绝坏样本（M3） ----------------

def test_08_contract_validators_reject_bad_samples():
    with pytest.raises(ContractViolation):
        validate_contract_a({})
    with pytest.raises(ContractViolation):
        validate_contract_a({"role_id": "unknown"})
    with pytest.raises(ContractViolation):
        validate_contract_a({"role_id": "academy", "state": "alert"})

    good = {
        "ts": 1730473000.0,
        "topic": "饮食",
        "note": "喜欢喝温水",
        "kind": "fact",
        "dedupe_key": contract_memory_dedupe_key("fact", "喜欢喝温水"),
    }
    assert validate_contract_b(dict(good)) is True
    assert validate_contract_b({**good, "schema_version": "v4.2"}) is True
    with pytest.raises(ContractViolation):
        validate_contract_b({**good, "note": "   "})
    with pytest.raises(ContractViolation):
        validate_contract_b({**good, "ts": "2026-01-01T00:00:00Z"})
    with pytest.raises(ContractViolation):
        validate_contract_b({**good, "dedupe_key": "short"})
    with pytest.raises(ContractViolation):
        validate_contract_b({**good, "schema_version": "vX"})
    with pytest.raises(ContractViolation):
        validate_contract_b({**good, "kind": "unknown_kind"})

    envelope = {
        "confirm_id": "r2-ok-01",
        "decision": "approve",
        "reason": "人工确认",
        "idempotency_key": "idem-fixed-0001",
    }
    assert validate_contract_d(dict(envelope)) is True
    with pytest.raises(ContractViolation):
        validate_contract_d({**envelope, "decision": "maybe"})
    with pytest.raises(ContractViolation):
        validate_contract_d({**envelope, "confirm_id": "x"})
    with pytest.raises(ContractViolation):
        validate_contract_d({**envelope, "idempotency_key": "short"})
    with pytest.raises(ContractViolation):
        validate_contract_d({**envelope, "reason": "A" * (CONTRACT_D_MAX_TEXT_CHARS + 1)})

    with pytest.raises(ContractViolation):
        validate_contract_c("   ")
    assert validate_contract_c("好的") is True

    # 契约 E：敏感键名单与正则 100% 同步（含三个被禁用的 token 头）
    for name in CONTRACT_E_SENSITIVE_KEY_NAMES:
        assert contract_is_sensitive_key(name), f"敏感键名未被识别：{name}"
    for header in ("x-pet-token", "x-mobile-token", "x-puppy-token"):
        assert header in CONTRACT_E_SENSITIVE_KEY_NAMES
    assert validate_contract_e() is True
    assert contract_redact_local_paths(r"\\server\share\file.txt") == CONTRACT_E_LOCAL_PATH_TOKEN
    assert CONTRACT_E_REDACTED_TOKEN == "[REDACTED]"
