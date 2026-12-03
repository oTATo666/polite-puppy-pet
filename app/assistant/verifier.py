"""方向 A 交付包验收员：纯内存流式 L1–L6 + 通用 verify_profile + 四档结论。

红线：检验 .zip 全程 zipfile.ZipFile.open() 分块算 SHA-256，绝不落盘解压；
硬上限成员数/压缩比/超时/嵌套深度，拦截 ..／绝对路径／盘符（防 Zip Slip）。
结论卡固定附声明：哈希吻合只证明文件与报告一致，不证明门禁设计有效，也不证明代码正确。
"""
from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import re
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from app.assistant.collectors import base
from app.core import db, paths
from app.core.db import write_tx

DISCLAIMER = "哈希吻合只证明文件与报告一致，不证明门禁设计有效，也不证明代码正确。"
VERDICT_LABELS = {
    "trusted": "可信",
    "partial": "部分可信",
    "mismatch": "不吻合",
    "undetermined": "无法判定",
}
BUNDLED_PROFILES = Path(__file__).resolve().parent / "verify_profiles"
_CHUNK = 65536


class VerifyError(RuntimeError):
    pass


class _SafetyAbort(Exception):
    def __init__(self, kind: str, member: str = ""):
        self.kind = kind
        self.member = member
        super().__init__(f"{kind}:{member}")


class _Timeout(Exception):
    pass


def load_profile(name: str = "promise_style", data_dir: Path | None = None) -> dict:
    ud_dir = paths.ensure_data_dir(data_dir) / "verify_profiles"
    ud_file = ud_dir / f"{name}.json"
    if ud_file.exists():
        return json.loads(ud_file.read_text(encoding="utf-8"))
    bundled = BUNDLED_PROFILES / f"{name}.json"
    if bundled.exists():
        profile = json.loads(bundled.read_text(encoding="utf-8"))
        ud_file.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return profile
    raise VerifyError(f"未知 verify_profile: {name}")


def _limits(cfg: dict) -> dict:
    verify = cfg.get("verify", {})
    return {
        "max_members": int(verify.get("max_members", 50000)),
        "max_ratio": float(verify.get("max_compression_ratio", 200)),
        "timeout_s": float(verify.get("timeout_s", 120)),
        "max_depth": int(verify.get("max_nesting_depth", 2)),
    }


def _dget(data: Any, path: str, default: Any = None) -> Any:
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def _check_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise _Timeout()


def _file_sha256(path: Path, deadline: float) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            _check_deadline(deadline)
            chunk = fp.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _stream_sha(zf: zipfile.ZipFile, info: zipfile.ZipInfo, deadline: float) -> str:
    digest = hashlib.sha256()
    read = 0
    with zf.open(info, "r") as fp:
        while True:
            _check_deadline(deadline)
            chunk = fp.read(_CHUNK)
            if not chunk:
                break
            read += len(chunk)
            if read > info.file_size:
                raise _SafetyAbort("ratio", info.filename)
            digest.update(chunk)
    return digest.hexdigest()


def _read_bytes(zf: zipfile.ZipFile, info: zipfile.ZipInfo, deadline: float) -> bytes:
    buf = io.BytesIO()
    read = 0
    with zf.open(info, "r") as fp:
        while True:
            _check_deadline(deadline)
            chunk = fp.read(_CHUNK)
            if not chunk:
                break
            read += len(chunk)
            if read > info.file_size:
                raise _SafetyAbort("ratio", info.filename)
            buf.write(chunk)
    return buf.getvalue()


def _safety_scan(zf: zipfile.ZipFile, limits: dict, deadline: float) -> list[zipfile.ZipInfo]:
    infos = zf.infolist()
    if len(infos) > limits["max_members"]:
        raise _SafetyAbort("members", str(len(infos)))
    for info in infos:
        _check_deadline(deadline)
        if base.drive_or_abs_or_dotdot(info.filename):
            raise _SafetyAbort("zip_slip", info.filename)
        if info.file_size > 0 and info.compress_size > 0:
            if info.file_size / info.compress_size > limits["max_ratio"]:
                raise _SafetyAbort("ratio", info.filename)
    return infos


def _read_json(zf: zipfile.ZipFile, name: str, deadline: float) -> Any:
    raw = _read_bytes(zf, zf.getinfo(name), deadline)
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise VerifyError(f"{name} 解析失败: {type(exc).__name__}") from exc


def _diff(result: dict, level: int, kind: str, file: str = "", expected: Any = "", actual: Any = "") -> None:
    result["differences"].append(
        {"level": level, "kind": kind, "file": file, "expected": str(expected), "actual": str(actual)}
    )


def _norm_path(name: Any) -> str:
    """归一化清单/成员路径：反斜杠→正斜杠、去 leading ./，避免 Windows 清单误报缺失。"""
    norm = str(name).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _common_top(name_index: dict) -> str:
    """若所有成员共享单一顶层目录（如交付包外层文件夹 / 内层源码根），返回该前缀。"""
    if not name_index:
        return ""
    firsts = {k.split("/", 1)[0] for k in name_index}
    if len(firsts) == 1 and all("/" in k for k in name_index):
        return next(iter(firsts)) + "/"
    return ""


def _bases(name_index: dict) -> list[str]:
    """清单相对路径的候选基准前缀：共享顶层目录 + 根，兼容嵌套交付包与根级构造包。"""
    top = _common_top(name_index)
    return [top, ""] if top else [""]


def _resolve(name_index: dict, rel: Any, bases: list[str]) -> str | None:
    norm = _norm_path(rel)
    for b in bases:
        actual = name_index.get(b + norm if b else norm)
        if actual is not None:
            return actual
    return None


def _find_shallowest(name_index: dict, pattern: str) -> str | None:
    """按 basename 或全路径 glob（大小写不敏感）匹配，取路径最浅者（交付清单优先于资产清单）。"""
    pat = pattern.lower()
    cands = [
        norm for norm in name_index
        if fnmatch.fnmatch(norm.lower(), pat) or fnmatch.fnmatch(Path(norm).name.lower(), pat)
    ]
    if not cands:
        return None
    cands.sort(key=lambda n: (n.count("/"), n))
    return name_index[cands[0]]


def _actual_sha(zf: zipfile.ZipFile, name_index: dict, name: str, deadline: float, bases: list[str]) -> str | None:
    actual = _resolve(name_index, name, bases)
    if actual is None:
        return None
    return _stream_sha(zf, zf.getinfo(actual), deadline)


def _level_sha256sums(zf, name_index, profile, limits, deadline, result) -> bool:
    """L1：SHA256SUMS.txt 逐文件重算。返回是否执行（清单存在）。"""
    sums_name = profile.get("sha256sums_file", "SHA256SUMS.txt")
    sums_actual = _find_shallowest(name_index, sums_name)
    if sums_actual is None:
        result["downgrade_reasons"].append(f"无 {sums_name}，L1 降级")
        return False
    bases = _bases(name_index)
    raw = _read_bytes(zf, zf.getinfo(sums_actual), deadline).decode("utf-8", "replace")
    matched = total = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            continue
        declared, rel = parts[0].lower(), parts[1].lstrip("*").strip()
        total += 1
        actual = _actual_sha(zf, name_index, rel, deadline, bases)
        if actual is None:
            _diff(result, 1, "missing_in_package", rel, declared, "<缺失>")
        elif actual != declared:
            _diff(result, 1, "hash_mismatch", rel, declared, actual)
        else:
            matched += 1
    result["summary"]["l1"] = f"{matched}/{total}"
    result["level_reached"] = max(result["level_reached"], 1)
    return True


def _find_report(zf, name_index, profile) -> str | None:
    return _find_shallowest(name_index, profile.get("report_glob", "*acceptance_report*"))


_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX40 = re.compile(r"\b[0-9a-fA-F]{40}\b")
_NUMISH = re.compile(r"^[\d,\.]+$")


def _parse_md_report(text: str, name_index: dict, bases: list[str], checked: dict) -> dict:
    """解析 Markdown 验收报告：交付级哈希表 + 缺失产物 + 门禁条数 + 提交号。

    应用内部锁定文件行（在 checked_files_sha256 中，归 L4）排除出 L2；交付级产物行
    若在包内解析不到且不在 checked_files 中，记为缺失，防止删产物时静默漏检。
    """
    checked_set = {_norm_path(k) for k in checked} if isinstance(checked, dict) else set()
    files: dict[str, str] = {}
    missing: dict[str, str] = {}
    gate_count = 0
    for line in text.splitlines():
        if "|" not in line:
            continue
        cells = [c.strip().strip("`").strip() for c in line.split("|") if c.strip()]
        if not cells:
            continue
        if any(c.strip("*").strip().upper() in ("PASS", "FAIL") for c in cells):
            gate_count += 1
        hashes = [c for c in cells if _HEX64.match(c)]
        if not hashes:
            continue
        declared = hashes[0].lower()
        paths = [
            c for c in cells
            if c != hashes[0] and not _NUMISH.match(c)
            and ("/" in c or "\\" in c or re.search(r"\.\w+$", c))
        ]
        if not paths:
            continue
        rel = paths[0]
        if _resolve(name_index, rel, bases) is not None:
            files[rel] = declared
        elif _norm_path(rel) not in checked_set:
            missing[rel] = declared
    commit = _HEX40.search(text)
    return {
        "files_sha256": files,
        "missing": missing,
        "gate_count": gate_count,
        "git_commit_hash": commit.group(0) if commit else None,
    }


def _level_report(zf, name_index, profile, deadline, result, checked) -> dict | None:
    """L2：验收报告哈希表比对（JSON 或 Markdown）。返回报告 dict（供 L3/L5 交叉核对）。"""
    report_name = _find_report(zf, name_index, profile)
    if report_name is None:
        result["downgrade_reasons"].append("无验收报告，L2 降级")
        return None
    bases = _bases(name_index)
    fields = profile.get("fields", {})
    missing: dict = {}
    if report_name.lower().endswith(".json"):
        report = _read_json(zf, report_name, deadline)
        if not isinstance(report, dict):
            result["downgrade_reasons"].append("验收报告非 JSON 对象，L2 降级")
            return None
        hashes = _dget(report, fields.get("report_hashes", "files_sha256"), {})
    else:
        text = _read_bytes(zf, zf.getinfo(report_name), deadline).decode("utf-8", "replace")
        report = _parse_md_report(text, name_index, bases, checked)
        hashes = report["files_sha256"]
        missing = report["missing"]
    matched = total = 0
    if isinstance(hashes, dict):
        for rel, declared in hashes.items():
            total += 1
            declared = str(declared).lower()
            actual = _actual_sha(zf, name_index, rel, deadline, bases)
            if actual is None:
                _diff(result, 2, "missing_in_package", rel, declared, "<缺失>")
            elif actual != declared:
                _diff(result, 2, "report_hash_mismatch", rel, declared, actual)
            else:
                matched += 1
    for rel, declared in missing.items():
        total += 1
        _diff(result, 2, "missing_in_package", rel, str(declared).lower(), "<缺失>")
    result["summary"]["l2"] = f"{matched}/{total}"
    result["level_reached"] = max(result["level_reached"], 2)
    return report


def _level_gates(evidence, report, profile, result) -> None:
    """L3：overall_passed、各门禁 passed、门禁条数与报告声明一致。"""
    fields = profile.get("fields", {})
    overall = _dget(evidence, fields.get("overall_passed", "overall_passed"))
    gates = _dget(evidence, fields.get("gates", "gates"), [])
    passed_field = fields.get("gate_passed", "passed")
    if overall is not True:
        _diff(result, 3, "overall_not_passed", "", True, overall)
    if isinstance(gates, dict):
        items = list(gates.items())
    elif isinstance(gates, list):
        items = [(g.get("id", "?") if isinstance(g, dict) else "?", g) for g in gates]
    else:
        items = []
    gate_total = len(items)
    gate_ok = 0
    for gid, gate in items:
        if isinstance(gate, dict) and gate.get(passed_field) is True:
            gate_ok += 1
        else:
            _diff(result, 3, "gate_not_passed", str(gid), True,
                  gate.get(passed_field) if isinstance(gate, dict) else gate)
    if report is not None:
        declared_count = _dget(report, fields.get("report_gate_count", "gate_count"))
        if isinstance(declared_count, int) and declared_count != gate_total:
            _diff(result, 3, "gate_count_mismatch", "", declared_count, gate_total)
    result["summary"]["l3"] = f"{gate_ok}/{gate_total}"
    result["level_reached"] = max(result["level_reached"], 3)


def _level_inner(zf, name_index, evidence, profile, limits, deadline, result) -> None:
    """L4：checked_files_sha256 对内层源码包逐文件重算（最强证据）。"""
    fields = profile.get("fields", {})
    checked = _dget(evidence, fields.get("checked_files", "checked_files_sha256"), {})
    if not isinstance(checked, dict) or not checked:
        result["downgrade_reasons"].append("无 checked_files_sha256，L4 降级")
        return
    bases = _bases(name_index)
    inner_declared = _dget(evidence, fields.get("inner_package", "inner_source_package"))
    if inner_declared:
        inner_actual = _resolve(name_index, inner_declared, bases)
        if inner_actual is None:
            result["downgrade_reasons"].append(f"内层源码包 {inner_declared} 缺失，L4 降级")
            return
    else:
        inner_actual = _find_shallowest(name_index, profile.get("inner_source_glob", "*dev_src*.zip"))
        if inner_actual is None:
            result["downgrade_reasons"].append("内层源码包（*dev_src*.zip）缺失，L4 降级")
            return
    if limits["max_depth"] < 2:
        result["downgrade_reasons"].append("嵌套深度上限不足，L4 降级")
        return
    inner_bytes = _read_bytes(zf, zf.getinfo(inner_actual), deadline)
    try:
        inner_zf = zipfile.ZipFile(io.BytesIO(inner_bytes))
    except zipfile.BadZipFile as exc:
        raise VerifyError(f"内层源码包损坏: {type(exc).__name__}") from exc
    with inner_zf:
        inner_infos = _safety_scan(inner_zf, limits, deadline)
        # 坏样本 #23 守卫：当前已处第 2 层 zip，若内层仍含 .zip（深度 > max_depth），立即停止递归并告警
        deeper_zips = [i.filename for i in inner_infos if not i.is_dir() and i.filename.lower().endswith(".zip")]
        if deeper_zips and limits["max_depth"] <= 2:
            result["warnings"].append(
                f"嵌套 zip 深度超过上限（max_depth={limits['max_depth']}），已停止递归展开：{deeper_zips[0]}"
            )
        inner_index = {_norm_path(i.filename): i.filename for i in inner_infos if not i.is_dir()}
        inner_bases = _bases(inner_index)
        matched = total = 0
        for rel, declared in checked.items():
            total += 1
            declared = str(declared).lower()
            inner_file = _resolve(inner_index, rel, inner_bases)
            if inner_file is None:
                _diff(result, 4, "missing_in_inner_source", rel, declared, "<缺失>")
                continue
            actual = _stream_sha(inner_zf, inner_zf.getinfo(inner_file), deadline)
            if actual != declared:
                _diff(result, 4, "inner_source_hash_mismatch", rel, declared, actual)
            else:
                matched += 1
        result["summary"]["l4"] = f"{matched}/{total}"
    result["level_reached"] = max(result["level_reached"], 4)


def _level_git(evidence, report, profile, result) -> None:
    """L5：git.commit_hash 与报告一致、working_tree_clean。"""
    fields = profile.get("fields", {})
    commit = _dget(evidence, fields.get("commit_hash", "git.commit_hash"))
    clean = _dget(evidence, fields.get("working_tree_clean", "git.working_tree_clean"))
    if commit is None:
        result["downgrade_reasons"].append("无 git.commit_hash，L5 降级")
    else:
        result["summary"]["l5"] = str(commit)[:8]
        if report is not None:
            report_commit = _dget(report, fields.get("report_commit", "git_commit_hash"))
            if report_commit is not None and str(report_commit) != str(commit):
                _diff(result, 5, "commit_hash_mismatch", "", report_commit, commit)
    if clean is False:
        _diff(result, 5, "working_tree_dirty", "", True, False)
    result["level_reached"] = max(result["level_reached"], 5)


def _level_timestamps(evidence, profile, result) -> None:
    """L6：时间戳顺序弱提示（仅提示不否决）。"""
    fields = profile.get("fields", {})
    stamps = _dget(evidence, fields.get("timestamps", "timestamps"), {})
    if isinstance(stamps, dict):
        built = stamps.get("built_at")
        generated = stamps.get("evidence_at")
        if built and generated and str(generated) < str(built):
            result["warnings"].append("L6 弱提示：evidence 时间早于构建时间（仅提示，不否决）")
    result["level_reached"] = max(result["level_reached"], 6)


def _persist(conn, data_dir: Path, result: dict, now_dt: datetime) -> int:
    with write_tx(conn):
        cur = conn.execute(
            "INSERT INTO package_verifications"
            "(package_path_tail, package_sha256, profile_id, verdict, level_reached,"
            " evidence_sha256, differences_json, verified_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (
                result["package"], result.get("package_sha256"), result["profile_id"],
                result["verdict"], result["level_reached"], result.get("evidence_sha256"),
                json.dumps(result["differences"], ensure_ascii=False),
                now_dt.isoformat(timespec="seconds"),
            ),
        )
    row_id = int(cur.lastrowid)
    result["id"] = row_id
    ledger = data_dir / "ledgers" / f"verify_result_{row_id}.json"
    ledger.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result["ledger_path"] = str(ledger)
    return row_id


def verify_package(
    path: Path,
    cfg: dict,
    *,
    profile_name: str = "promise_style",
    data_dir: Path | None = None,
    conn=None,
    now_dt: datetime | None = None,
    persist: bool = True,
) -> dict:
    """对单个 .zip 交付包做只读流式验收，落库并导出账本，返回结论卡。

    persist=False 用于干跑预览：只算结论，不写 package_verifications/账本，
    避免污染按整包 SHA 的去重账本导致正式跑漏验新包。
    """
    path = Path(path)
    data_dir = paths.ensure_data_dir(data_dir)
    profile = load_profile(profile_name, data_dir)
    limits = _limits(cfg)
    now_dt = now_dt or datetime.now()
    deadline = time.monotonic() + limits["timeout_s"]
    own_conn = conn is None
    conn = conn or db.init_db(paths.db_path(data_dir))

    result: dict[str, Any] = {
        "package": base.path_tail(path, 2),
        "package_path": str(path),
        "package_sha256": None,
        "profile_id": profile.get("profile_id", profile_name),
        "verdict": "undetermined",
        "verdict_label": VERDICT_LABELS["undetermined"],
        "level_reached": 0,
        "differences": [],
        "warnings": [],
        "downgrade_reasons": [],
        "summary": {},
        "evidence_sha256": None,
        "disclaimer": DISCLAIMER,
        "verified_at": now_dt.isoformat(timespec="seconds"),
    }

    try:
        if not path.exists() or not path.is_file():
            raise VerifyError(f"交付包不存在或不是文件: {base.path_tail(path, 2)}")
        result["package_sha256"] = _file_sha256(path, deadline)
        with zipfile.ZipFile(path) as zf:
            infos = _safety_scan(zf, limits, deadline)
            name_index = {_norm_path(i.filename): i.filename for i in infos if not i.is_dir()}

            _level_sha256sums(zf, name_index, profile, limits, deadline, result)

            fields = profile.get("fields", {})
            evidence_name = profile.get("evidence_file", "evidence.json")
            evidence_actual = _find_shallowest(name_index, evidence_name)
            evidence = None
            checked: dict = {}
            if evidence_actual is None:
                result["downgrade_reasons"].append(f"无 {evidence_name}，一律无法判定")
            else:
                ev_raw = _read_bytes(zf, zf.getinfo(evidence_actual), deadline)
                result["evidence_sha256"] = hashlib.sha256(ev_raw).hexdigest()
                evidence = json.loads(ev_raw.decode("utf-8"))
                if not isinstance(evidence, dict):
                    raise VerifyError("evidence.json 顶层必须是 JSON 对象")
                checked = _dget(evidence, fields.get("checked_files", "checked_files_sha256"), {}) or {}

            report = _level_report(zf, name_index, profile, deadline, result, checked)

            if evidence is not None:
                _level_gates(evidence, report, profile, result)
                _level_inner(zf, name_index, evidence, profile, limits, deadline, result)
                _level_git(evidence, report, profile, result)
                _level_timestamps(evidence, profile, result)

                if result["differences"]:
                    result["verdict"] = "mismatch"
                elif result["downgrade_reasons"]:
                    result["verdict"] = "partial"
                else:
                    result["verdict"] = "trusted"
    except _SafetyAbort as exc:
        result["verdict"] = "undetermined"
        result["safety_abort"] = exc.kind
        result["downgrade_reasons"].append(f"安全拦截 {exc.kind}（{base.path_tail(exc.member, 2)}），零落盘")
    except _Timeout:
        result["verdict"] = "undetermined"
        result["downgrade_reasons"].append("验证超时，无法判定")
    except (zipfile.BadZipFile, VerifyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        result["verdict"] = "undetermined"
        result["downgrade_reasons"].append(f"包不可读：{type(exc).__name__}")

    result["verdict_label"] = VERDICT_LABELS[result["verdict"]]
    if persist:
        try:
            _persist(conn, data_dir, result, now_dt)
        finally:
            if own_conn:
                conn.close()
    elif own_conn:
        conn.close()
    return result


def discover_packages(watch_dirs: list, conn, *, hash_timeout_s: float = 120) -> list[Path]:
    """只读发现 watch_dirs 中尚未验过的 .zip（按整包 SHA-256 去重）。

    仅对确定性结论（trusted/partial/mismatch）去重；undetermined（如瞬时超时）
    保留可重试，避免一次失败后永久漏验。
    """
    known = {
        row["package_sha256"]
        for row in conn.execute(
            "SELECT DISTINCT package_sha256 FROM package_verifications"
            " WHERE package_sha256 IS NOT NULL AND verdict IN ('trusted', 'partial', 'mismatch')"
        )
    }
    found: list[Path] = []
    seen: set[Path] = set()
    for directory in watch_dirs or []:
        root = Path(directory)
        if not root.is_dir():
            continue
        for file in sorted(root.glob("*.zip")):
            resolved = file.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                digest = _file_sha256(file, time.monotonic() + hash_timeout_s)
            except (OSError, _Timeout):
                continue
            if digest not in known:
                found.append(file)
    return found


def discover_and_verify(
    cfg: dict, conn, data_dir: Path | None = None, *, persist: bool = True
) -> list[dict]:
    """夜间日报联动：发现新包并排队只读验证，返回结论卡列表。"""
    data_dir = paths.ensure_data_dir(data_dir)
    verify_cfg = cfg.get("verify", {})
    watch_dirs = verify_cfg.get("watch_dirs", [])
    hash_timeout_s = float(verify_cfg.get("timeout_s", 120))
    packages = discover_packages(watch_dirs, conn, hash_timeout_s=hash_timeout_s)
    results = []
    for package in packages:
        results.append(verify_package(package, cfg, data_dir=data_dir, conn=conn, persist=persist))
    return results