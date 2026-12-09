"""外置数据目录显式 4 级解析（AG-6a）。

严格锁定 4 级显式优先级，彻底禁止任何隐式向上探测父目录：
1) CLI `--data-dir <path>`（最高优先级）；
2) 环境变量 `POLITE_PUPPY_DATA_DIR`；
3) 便携模式：EXE / 程序同级存在 `user_data/` 目录即用它；
4) 否则 `%LOCALAPPDATA%\\PolitePuppyNext\\`。

运行时数据绝不写入 PyInstaller `_internal/`。
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

ENV_VAR = "POLITE_PUPPY_DATA_DIR"
APP_DIR_NAME = "PolitePuppyNext"

SUBDIRS = (
    "reports",
    "ledgers",
    "backups",
    "skins",
    "voices",
    "songs",
    "verify_profiles",
    "logs",
    "webview2",
)


class UnsafeDataDirError(RuntimeError):
    """数据目录落在 PyInstaller _internal/ 等禁止位置。"""


@dataclass(frozen=True)
class DataDirResolution:
    path: Path
    level: int
    source: str

    @property
    def label(self) -> str:
        return f"{self.level} ({self.source})"


def program_root() -> Path:
    """仅用于便携模式检测 EXE / 程序同级 `user_data/`，严禁用于定位内置只读资源。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _reject_internal(path: Path) -> Path:
    if "_internal" in path.parts:
        raise UnsafeDataDirError(f"数据目录禁止位于 _internal/ 内: {path}")
    return path


def resolve_data_dir_with_source(
    cli_data_dir: Path | str | None = None,
) -> DataDirResolution:
    """按 4 级显式规则解析数据目录并返回来源级（1/2/3/4）。"""
    # 1) CLI --data-dir（最高优先级）
    if cli_data_dir is not None and str(cli_data_dir).strip():
        resolved = _reject_internal(Path(cli_data_dir).expanduser().resolve())
        return DataDirResolution(path=resolved, level=1, source="cli")

    # 2) 环境变量 POLITE_PUPPY_DATA_DIR
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        resolved = _reject_internal(Path(env).expanduser().resolve())
        return DataDirResolution(path=resolved, level=2, source="env")

    # 3) 便携模式：仅检测 EXE / 程序同级 user_data/（绝不向上探测父目录）
    portable = program_root() / "user_data"
    if portable.is_dir():
        resolved = _reject_internal(portable.resolve())
        return DataDirResolution(path=resolved, level=3, source="portable")

    # 4) 默认回落 %LOCALAPPDATA%\PolitePuppyNext\
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    resolved = _reject_internal((base / APP_DIR_NAME).resolve())
    return DataDirResolution(path=resolved, level=4, source="localappdata")


def resolve_data_dir(cli_data_dir: Path | str | None = None) -> Path:
    return resolve_data_dir_with_source(cli_data_dir=cli_data_dir).path


def ensure_data_dir(data_dir: Path | str | None = None) -> Path:
    root = _reject_internal(
        Path(data_dir).expanduser().resolve() if data_dir else resolve_data_dir()
    )
    root.mkdir(parents=True, exist_ok=True)
    for name in SUBDIRS:
        (root / name).mkdir(exist_ok=True)
    return root


def data_path(*parts: str, data_dir: Path | str | None = None) -> Path:
    return ensure_data_dir(data_dir).joinpath(*parts)


def db_path(data_dir: Path | str | None = None) -> Path:
    return data_path("puppy.db", data_dir=data_dir)


def config_path(data_dir: Path | str | None = None) -> Path:
    return data_path("config.json", data_dir=data_dir)


def webview_storage_dir(data_dir: Path | str | None = None) -> Path:
    """固定外置 WebView2 持久化目录（user_data/webview2），禁止落入 _internal/。"""
    target = data_path("webview2", data_dir=data_dir)
    target.mkdir(parents=True, exist_ok=True)
    return target


def migrate_missing_files(src_dir: Path | str, dst_dir: Path | str) -> dict[str, int]:
    """首次从旧数据目录迁移时仅复制缺失文件，绝不覆盖目标目录已有数据。"""
    src = Path(src_dir).expanduser().resolve()
    dst = _reject_internal(Path(dst_dir).expanduser().resolve())
    copied = 0
    skipped = 0
    if not src.is_dir() or src == dst:
        return {"copied": 0, "skipped": 0}
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if target.exists():
            skipped += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
        copied += 1
    return {"copied": copied, "skipped": skipped}
