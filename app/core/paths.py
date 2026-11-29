"""外置数据目录解析：环境变量 > 程序根目录同级 user_data/ > %LOCALAPPDATA%。

运行时数据绝不写入 PyInstaller `_internal/`。
"""
from __future__ import annotations

import os
import sys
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
)


class UnsafeDataDirError(RuntimeError):
    """数据目录落在 PyInstaller _internal/ 等禁止位置。"""


def program_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _reject_internal(path: Path) -> Path:
    if "_internal" in path.parts:
        raise UnsafeDataDirError(f"数据目录禁止位于 _internal/ 内: {path}")
    return path


def resolve_data_dir() -> Path:
    env = os.environ.get(ENV_VAR)
    if env:
        return _reject_internal(Path(env).expanduser().resolve())

    sibling = program_root().parent / "user_data"
    if sibling.is_dir():
        return _reject_internal(sibling.resolve())

    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return _reject_internal((base / APP_DIR_NAME).resolve())


def ensure_data_dir(data_dir: Path | None = None) -> Path:
    root = _reject_internal(Path(data_dir) if data_dir else resolve_data_dir())
    root.mkdir(parents=True, exist_ok=True)
    for name in SUBDIRS:
        (root / name).mkdir(exist_ok=True)
    return root


def data_path(*parts: str, data_dir: Path | None = None) -> Path:
    return ensure_data_dir(data_dir).joinpath(*parts)


def db_path(data_dir: Path | None = None) -> Path:
    return data_path("puppy.db", data_dir=data_dir)


def config_path(data_dir: Path | None = None) -> Path:
    return data_path("config.json", data_dir=data_dir)