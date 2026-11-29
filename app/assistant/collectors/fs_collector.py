"""文件痕迹只读扫描：窗口内新增/修改计数、体积变化、新增压缩包；忽略名单 + 熔断 + 路径脱敏。"""
from __future__ import annotations

import fnmatch
import os
import time
from pathlib import Path
from typing import Any

from app.assistant.collectors import base

ARCHIVE_SUFFIXES = {".zip", ".7z", ".rar"}


def _is_ignored(name: str, exact: set[str], globs: list[str]) -> bool:
    if name in exact:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in globs)


def scan(
    cfg: dict,
    window_start: float,
    window_end: float,
    *,
    roots: list[str] | None = None,
) -> dict:
    scan_cfg = cfg.get("scan", {})
    roots = roots if roots is not None else scan_cfg.get("roots", [])
    ignore = scan_cfg.get("ignore", [])
    exact = {item for item in ignore if "*" not in item and "?" not in item}
    globs = [item for item in ignore if "*" in item or "?" in item]
    max_files = int(scan_cfg.get("max_files_per_dir", 20000))
    timeout_s = float(scan_cfg.get("timeout_s", 5))
    tail_levels = int(cfg.get("report", {}).get("path_tail_levels", 2))
    deadline = time.monotonic() + timeout_s

    result: dict[str, Any] = {
        "files_added": 0,
        "files_modified": 0,
        "bytes_added": 0,
        "bytes_modified": 0,
        "new_archives": [],
        "truncated": False,
        "roots_scanned": 0,
        "warnings": [],
    }

    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():
            result["warnings"].append(f"扫描根不存在：{base.path_tail(root, tail_levels)}")
            continue
        result["roots_scanned"] += 1
        for dirpath, dirnames, filenames in os.walk(root_path):
            if time.monotonic() >= deadline:
                result["truncated"] = True
                result["warnings"].append("扫描超时（已截断）")
                return result
            dirnames[:] = [d for d in dirnames if not _is_ignored(d, exact, globs)]
            if len(filenames) > max_files:
                result["truncated"] = True
                result["warnings"].append(
                    f"单目录文件数超上限 {max_files}（已截断）：{base.path_tail(dirpath, tail_levels)}"
                )
                return result
            for name in filenames:
                if _is_ignored(name, exact, globs):
                    continue
                file = Path(dirpath) / name
                try:
                    stat = file.stat()
                except OSError:
                    continue
                mtime = stat.st_mtime
                ctime = getattr(stat, "st_ctime", mtime)
                in_window = window_start <= mtime < window_end
                created_in_window = window_start <= ctime < window_end
                if not in_window and not created_in_window:
                    continue
                if created_in_window:
                    result["files_added"] += 1
                    result["bytes_added"] += stat.st_size
                    if file.suffix.lower() in ARCHIVE_SUFFIXES:
                        result["new_archives"].append(base.path_tail(file, tail_levels))
                else:
                    result["files_modified"] += 1
                    result["bytes_modified"] += stat.st_size
    return result