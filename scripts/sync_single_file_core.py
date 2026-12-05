# -*- coding: utf-8 -*-
"""AG-8：单档版 `小狗核心.py` 契约标定区块同步 / 三端漂移检测。

用法：
    python scripts/sync_single_file_core.py --check
    python scripts/sync_single_file_core.py --check --core-file D:\\path\\小狗核心.py
    python scripts/sync_single_file_core.py --sync  --core-file D:\\path\\小狗核心.py
    python scripts/sync_single_file_core.py --emit-schemas

规则：
- 单源唯一来源：app/core/contract/spec.py（纯标准库，只含常量与校验函数，
  不含 Schema 生成器与任何文件读取函数）；
- `--sync` 仅重写 `# >>> CONTRACT_SYNC_START` 与 `# <<< CONTRACT_SYNC_END` 之间的标定区块：
  * 目标文件缺少标记时直接报错退出，绝不静默往末尾注入代码；
  * 同步前强制执行 stdlib-only 校验、同名符号冲突检测、整文件 ast.parse 与区块独立 exec 指纹校验；
  * 采用字节级拼接，区块外字节零改动，并保留原文件换行符与 BOM；
  * 写入前自动备份（`.bak` 结尾，受 .gitignore 覆盖），写入后复核，失败自动回滚；
- `--check` 校验「仓库契约单源 / contracts/*.schema.json / 单档版区块」三者一致，
  漂移时返回非 0 退出码并打印差异；未检出单档版时清晰汇报 NOT_FOUND 并返回 0；
- 绝不改写外置 user_data/，绝不发起任何网络请求。
"""
from __future__ import annotations

import argparse
import ast
import difflib
import json
import re
import shutil
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SPEC_PATH = REPO_ROOT / "app" / "core" / "contract" / "spec.py"
DEFAULT_CONTRACTS_DIR = REPO_ROOT / "contracts"

START_MARK = "# >>> CONTRACT_SYNC_START"
END_MARK = "# <<< CONTRACT_SYNC_END"
_START_TEXT_RE = re.compile(r"^# >>> CONTRACT_SYNC_START[^\r\n]*\r?\n", re.MULTILINE)
_END_TEXT_RE = re.compile(r"^# <<< CONTRACT_SYNC_END[^\r\n]*\r?\n", re.MULTILINE)
_START_BYTES_RE = re.compile(rb"^# >>> CONTRACT_SYNC_START[^\r\n]*\r?\n", re.MULTILINE)
_END_BYTES_RE = re.compile(rb"^# <<< CONTRACT_SYNC_END[^\r\n]*\r?\n", re.MULTILINE)

# 单档版区块只允许这些标准库导入（与 spec.py 保持一致）
ALLOWED_IMPORT_ROOTS = frozenset({"dataclasses", "typing", "json", "re", "hashlib", "types"})

DEFAULT_CORE_CANDIDATES = (
    REPO_ROOT / "小狗核心.py",
    REPO_ROOT / "legacy_v29" / "小狗核心.py",
    REPO_ROOT.parent / "小狗核心.py",
)

BOM = b"\xef\xbb\xbf"


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _spec_source() -> str:
    """读取契约单源全文（统一 LF，保证以单个换行结尾）。"""
    return _norm(SPEC_PATH.read_text(encoding="utf-8")).rstrip("\n") + "\n"


def _render_block() -> str:
    return f"{START_MARK}\n{_spec_source()}{END_MARK}\n"


def _find_core(explicit: str | None) -> Path | None:
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        return candidate if candidate.is_file() else None
    for candidate in DEFAULT_CORE_CANDIDATES:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _check_stdlib_only(source: str) -> list[str]:
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in ALLOWED_IMPORT_ROOTS:
                    offenders.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if node.level != 0 or root not in ALLOWED_IMPORT_ROOTS:
                offenders.append(node.module or ".")
    return offenders


def _bound_names(tree: ast.Module, *, skip_imports: bool = True) -> set[str]:
    """收集模块顶层绑定的名字（默认忽略 import 绑定，避免 re/json 等误报冲突）。"""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not skip_imports:
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".", 1)[0])
    return names


def _collision_names(text: str) -> list[str]:
    """检测区块内外同名符号冲突（仅比较赋值/函数/类绑定）。"""
    start = _START_TEXT_RE.search(text)
    end = _END_TEXT_RE.search(text, pos=start.end()) if start else None
    if start is None or end is None:
        return []
    tree = ast.parse(text)
    block_start_line = text.count("\n", 0, start.start()) + 1
    block_end_line = text.count("\n", 0, end.end()) + 1
    inside: set[str] = set()
    outside: set[str] = set()
    for node in tree.body:
        target = inside if block_start_line <= node.lineno <= block_end_line else outside
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            target.add(node.name)
        elif isinstance(node, ast.Assign):
            for item in node.targets:
                if isinstance(item, ast.Name):
                    target.add(item.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target.add(node.target.id)
    return sorted(inside & outside)


def _exec_block(body: str) -> dict:
    namespace: dict = {}
    code = compile(ast.parse(body), "<CONTRACT_BLOCK>", "exec")
    exec(code, namespace)  # noqa: S102 - 仅执行零副作用契约常量与校验函数定义
    return namespace


def _block_body_from_text(text: str) -> tuple[str | None, str]:
    """返回 (区块正文, 状态)；区块正文统一 LF 并保留结尾换行。"""
    start = _START_TEXT_RE.search(text)
    if start is None:
        return None, "缺少 CONTRACT_SYNC_START 标记"
    end = _END_TEXT_RE.search(text, pos=start.end())
    if end is None:
        return None, "缺少 CONTRACT_SYNC_END 标记"
    return _norm(text[start.end():end.start()]), "OK"


def _schema_paths(contracts_dir: Path) -> list[str]:
    return sorted(p.name for p in contracts_dir.glob("contract_*.schema.json"))


def _check_schemas(contracts_dir: Path) -> list[str]:
    from app.core.contract.schema import contract_schema_documents
    from app.core.contract.spec import contract_fingerprint

    problems: list[str] = []
    expected = contract_schema_documents()
    for name, doc in expected.items():
        path = contracts_dir / name
        if not path.is_file():
            problems.append(f"缺少静态 Schema：{name}")
            continue
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{name} 无法解析：{exc}")
            continue
        if on_disk != doc:
            problems.append(f"{name} 与契约单源不一致（枚举/版本/脱敏规则漂移）")
        elif on_disk.get("x-contract-fingerprint") != contract_fingerprint():
            problems.append(f"{name} 指纹与单源不一致")
    for name in _schema_paths(contracts_dir):
        if name not in expected:
            problems.append(f"存在未知的静态 Schema：{name}（应删除或纳入单源）")
    return problems


def _emit_schemas(contracts_dir: Path) -> int:
    from app.core.contract.schema import contract_schema_documents

    contracts_dir.mkdir(parents=True, exist_ok=True)
    docs = contract_schema_documents()
    for name, doc in docs.items():
        target = contracts_dir / name
        target.write_text(
            json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(f"[OK] 已生成 {target.relative_to(REPO_ROOT) if target.is_relative_to(REPO_ROOT) else target}")
    print(f"RESULT: EMITTED（{len(docs)} 份 Schema）")
    return 0


def _check_core(core: Path | None) -> tuple[list[str], list[str], str]:
    from app.core.contract.spec import CONTRACT_VERSION, contract_fingerprint

    infos: list[str] = []
    problems: list[str] = []
    if core is None:
        return problems, infos, "NOT_FOUND"

    raw = core.read_bytes()
    text = raw.decode("utf-8-sig")
    body, status = _block_body_from_text(text)
    if body is None:
        problems.append(f"单档版缺少标定区块：{status}（拒绝静默追加，请先在核心文件内加入起止标记）")
        return problems, infos, "DRIFT"

    expected_body = _spec_source()
    if _norm(body) != _norm(expected_body):
        diff = "".join(
            difflib.unified_diff(
                expected_body.splitlines(keepends=True),
                body.splitlines(keepends=True),
                fromfile="契约单源 app/core/contract/spec.py",
                tofile=f"单档版区块 {core.name}",
                n=2,
            )
        )
        preview = "\n".join(diff.splitlines()[:60])
        problems.append(f"单档版区块与契约单源不一致；差异预览：\n{preview}")
        return problems, infos, "DRIFT"

    try:
        namespace = _exec_block(body)
        version = namespace.get("CONTRACT_VERSION")
        fingerprint = namespace.get("contract_fingerprint")()
    except Exception as exc:  # noqa: BLE001 - 需要把任意执行失败汇报为漂移
        problems.append(f"单档版区块执行失败：{type(exc).__name__}: {exc}")
        return problems, infos, "DRIFT"

    if version != CONTRACT_VERSION:
        problems.append(f"单档版区块版本漂移：{version!r} != {CONTRACT_VERSION!r}")
    if fingerprint != contract_fingerprint():
        problems.append("单档版区块指纹漂移")
    offenders = _check_stdlib_only(body)
    if offenders:
        problems.append(f"单档版区块引入非标准库依赖：{offenders}")
    collisions = _collision_names(text)
    if collisions:
        problems.append(f"单档版区块与核心文件存在同名符号冲突：{collisions}")
    if not problems:
        infos.append(f"单档版区块一致（{core.name}，{len(body.splitlines())} 行）")
    return problems, infos, ("DRIFT" if problems else "OK")


def _do_check(core_file: str | None, contracts_dir: Path) -> int:
    from app.core.contract.spec import CONTRACT_VERSION, contract_fingerprint

    print(f"[INFO] 契约单源：{SPEC_PATH}")
    print(f"[INFO] 契约版本：{CONTRACT_VERSION}  指纹：{contract_fingerprint()[:16]}")

    spec_offenders = _check_stdlib_only(_spec_source())
    if spec_offenders:
        print(f"[DRIFT] 契约单源引入非标准库依赖：{spec_offenders}")

    schema_problems = _check_schemas(contracts_dir)
    expected_names = set(_schema_paths(contracts_dir))
    for name in sorted(expected_names):
        if any(name in p for p in schema_problems):
            continue
        print(f"[OK] {name} 与单源一致")
    for problem in schema_problems:
        print(f"[DRIFT] {problem}")

    core = _find_core(core_file)
    core_problems, core_infos, core_status = _check_core(core)
    if core_status == "NOT_FOUND":
        print("[SKIP] 未检出单档版 小狗核心.py（可用 --core-file <path> 指定）；核心区块未比对")
    else:
        for info in core_infos:
            print(f"[OK] {info}")
        for problem in core_problems:
            print(f"[DRIFT] {problem}")

    all_problems = schema_problems + core_problems + (["契约单源非标准库依赖"] if spec_offenders else [])
    if all_problems:
        print(f"RESULT: DRIFT（core={core_status}，schemas={'DRIFT' if schema_problems else 'OK'}）")
        return 1
    print(f"RESULT: OK（core={core_status}，schemas=OK）")
    return 0


def _do_sync(core_file: str | None) -> int:
    from app.core.contract.spec import CONTRACT_VERSION, contract_fingerprint

    core = _find_core(core_file)
    if core is None:
        target = core_file or "小狗核心.py（默认候选路径）"
        print(f"[ERROR] 未检出单档版核心文件：{target}")
        print("        请用 --core-file <path> 指定单档版 `小狗核心.py` 后重试。")
        return 2

    raw = core.read_bytes()
    had_bom = raw.startswith(BOM)
    body_bytes = raw[len(BOM):] if had_bom else raw
    newline = b"\r\n" if b"\r\n" in body_bytes else b"\n"

    start = _START_BYTES_RE.search(body_bytes)
    end = _END_BYTES_RE.search(body_bytes, pos=start.end()) if start else None
    if start is None or end is None:
        print("[ERROR] 目标文件缺少 CONTRACT_SYNC 起止标记，拒绝静默追加代码。")
        print(f"        请先在 {core.name} 中加入两行标记后重试：")
        print(f"        {START_MARK}")
        print(f"        {END_MARK}")
        return 2

    prefix = body_bytes[:start.start()]
    suffix = body_bytes[end.end():]
    block_text = _render_block()
    block_bytes = block_text.replace("\n", "\r\n").encode("utf-8") if newline == b"\r\n" else block_text.encode("utf-8")
    new_body = prefix + block_bytes + suffix
    new_raw = (BOM if had_bom else b"") + new_body

    # 写入前安全校验：整文件 ast.parse + 区块独立 exec + stdlib-only + 指纹 + 同名冲突
    try:
        new_text = new_raw.decode("utf-8-sig")
        ast.parse(new_text)
        body, status = _block_body_from_text(new_text)
        if body is None:
            raise RuntimeError(status)
        offenders = _check_stdlib_only(body)
        if offenders:
            raise RuntimeError(f"区块引入非标准库依赖：{offenders}")
        collisions = _collision_names(new_text)
        if collisions:
            raise RuntimeError(f"区块与核心文件同名符号冲突：{collisions}")
        namespace = _exec_block(body)
        if namespace.get("CONTRACT_VERSION") != CONTRACT_VERSION:
            raise RuntimeError("区块版本校验失败")
        if namespace.get("contract_fingerprint")() != contract_fingerprint():
            raise RuntimeError("区块指纹校验失败")
    except Exception as exc:  # noqa: BLE001 - 任何失败都不得落盘
        print(f"[ERROR] 同步前校验失败，未写入任何内容：{type(exc).__name__}: {exc}")
        return 1

    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = core.with_name(f"{core.name}.ag8-{stamp}.bak")
    try:
        shutil.copy2(core, backup)
        core.write_bytes(new_raw)
        # 写入后复核：区块外字节零改动 + 整文件可解析 + 区块指纹一致
        after = core.read_bytes()
        after_body = after[len(BOM):] if after.startswith(BOM) else after
        if not after_body.startswith(prefix) or not after_body.endswith(suffix):
            raise RuntimeError("区块外字节被改动")
        if len(after_body) != len(new_body):
            raise RuntimeError("写入后长度不一致")
        after_text = after.decode("utf-8-sig")
        ast.parse(after_text)
        after_block, status = _block_body_from_text(after_text)
        if after_block is None:
            raise RuntimeError(status)
        namespace = _exec_block(after_block)
        if namespace.get("contract_fingerprint")() != contract_fingerprint():
            raise RuntimeError("写入后区块指纹校验失败")
    except Exception as exc:  # noqa: BLE001 - 写入失败自动回滚
        try:
            shutil.copy2(backup, core)
        except OSError:
            pass
        print(f"[ERROR] 写入失败已回滚：{type(exc).__name__}: {exc}")
        return 1

    print(f"[OK] 已同步契约 {CONTRACT_VERSION} 至 {core}")
    print(f"[OK] 同步前备份：{backup.name}")
    print(f"RESULT: SYNCED（{len(_spec_source().splitlines())} 行区块，区块外字节零改动）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AG-8 单档版契约区块同步 / 漂移检测")
    parser.add_argument("--sync", action="store_true", help="将契约 A–E 单源同步进单档版标定区块")
    parser.add_argument("--check", action="store_true", help="校验单源、静态 Schema 与单档版区块三者一致")
    parser.add_argument("--emit-schemas", action="store_true", help="按契约单源重新生成 contracts/*.schema.json")
    parser.add_argument("--core-file", default=None, help="单档版 `小狗核心.py` 显式路径")
    parser.add_argument("--contracts-dir", default=None, help="静态 Schema 目录（默认仓库 contracts/）")
    args = parser.parse_args(argv)

    if not (args.sync or args.check or args.emit_schemas):
        parser.print_help()
        return 2

    contracts_dir = Path(args.contracts_dir).expanduser().resolve() if args.contracts_dir else DEFAULT_CONTRACTS_DIR

    code = 0
    if args.emit_schemas:
        code = max(code, _emit_schemas(contracts_dir))
    if args.sync:
        code = max(code, _do_sync(args.core_file))
    if args.check:
        code = max(code, _do_check(args.core_file, contracts_dir))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
