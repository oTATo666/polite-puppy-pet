"""M6 音频中枢 · 素材清单校验与发布包守卫（内核第二块）。

两条硬约束来自计划书：
1. 音色/曲库属**用户私有素材**，只放 `user_data/voices`、`user_data/songs`；
2. **发布包不得包含曲库与音色**（M6 DoD 明确"发布包不含曲库"）。

本模块不加载音频、不依赖 torch，只做路径/哈希/清单结构校验。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

LEVEL_ERROR = "error"
LEVEL_WARN = "warn"

FORBIDDEN_DIRS = ("songs", "voices")
FORBIDDEN_SUFFIXES = (".wav", ".mp3", ".flac", ".m4a", ".mp4", ".aac", ".ogg")
REQUIRED_VOICE_FIELDS = ("id", "ref_wav", "sha256")
REQUIRED_SONG_FIELDS = ("id", "title", "file")


@dataclass(frozen=True)
class Issue:
    level: str
    code: str
    detail: str


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load(manifest: Path) -> tuple[dict | None, Issue | None]:
    if not manifest.is_file():
        return None, Issue(LEVEL_WARN, "manifest_missing", f"清单不存在：{manifest}")
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, Issue(LEVEL_ERROR, "manifest_broken", f"清单不可解析（{type(exc).__name__}）")
    if not isinstance(data, dict):
        return None, Issue(LEVEL_ERROR, "manifest_shape", "清单顶层必须是对象")
    return data, None


def _check_entries(manifest: Path, key: str, required: tuple[str, ...], file_field: str, hash_field: str | None) -> list[Issue]:
    data, issue = _load(manifest)
    if issue:
        return [issue]
    entries = data.get(key)
    if not isinstance(entries, list) or not entries:
        return [Issue(LEVEL_ERROR, "empty", f"{key} 为空或不是数组")]

    issues: list[Issue] = []
    base = manifest.parent
    seen: set[str] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            issues.append(Issue(LEVEL_ERROR, "entry_shape", f"{key}[{idx}] 不是对象"))
            continue
        missing = [f for f in required if not entry.get(f)]
        if missing:
            issues.append(Issue(LEVEL_ERROR, "field_missing", f"{key}[{idx}] 缺字段 {missing}"))
            continue
        ident = str(entry["id"])
        if ident in seen:
            issues.append(Issue(LEVEL_ERROR, "duplicate_id", f"{key} 重复 id：{ident}"))
        seen.add(ident)

        rel = str(entry[file_field])
        if Path(rel).is_absolute() or rel.startswith(("/", "\\")):
            issues.append(Issue(LEVEL_ERROR, "absolute_path", f"{ident} 必须用相对路径：{rel}"))
            continue
        target = base / rel
        if not target.is_file():
            issues.append(Issue(LEVEL_ERROR, "file_missing", f"{ident} 文件不存在：{rel}"))
            continue
        if hash_field and entry.get(hash_field):
            if _sha256(target) != str(entry[hash_field]).lower():
                issues.append(Issue(LEVEL_ERROR, "hash_mismatch", f"{ident} 哈希不符：{rel}"))
    return issues


def validate_voices(root: Path | str) -> list[Issue]:
    return _check_entries(Path(root) / "manifest.json", "voices", REQUIRED_VOICE_FIELDS, "ref_wav", "sha256")


def validate_songs(root: Path | str) -> list[Issue]:
    return _check_entries(Path(root) / "manifest.json", "songs", REQUIRED_SONG_FIELDS, "file", None)


def packaging_violations(names: Iterable[str]) -> list[str]:
    """给一组归档成员名，返回不应进发布包的项（曲库/音色/音视频文件）。"""
    bad: list[str] = []
    for raw in names:
        name = str(raw).replace("\\", "/").lstrip("./")
        parts = [p for p in name.split("/") if p]
        if any(p.lower() in FORBIDDEN_DIRS for p in parts):
            bad.append(name)
            continue
        if name.lower().endswith(FORBIDDEN_SUFFIXES):
            bad.append(name)
    return bad


def has_blocking_issue(issues: list[Issue]) -> bool:
    return any(i.level == LEVEL_ERROR for i in issues)
