"""统一只读资源定位（AG-6a）。

硬红线：
- 严禁使用可执行文件所在目录定位内置只读资源；
- 冻结态（PyInstaller 6 --onedir / --onefile）统一走 sys._MEIPASS（适配 _internal/），
  若无 _MEIPASS 则回退模块 __file__ 相对路径；
- 开发态走仓库根路径（Path(__file__).resolve().parents[2]）。
"""
from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """返回内置只读资源根目录（冻结态为 sys._MEIPASS，开发态为 repo 根）。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen() and meipass:
        return Path(meipass).resolve()
    return Path(__file__).resolve().parents[2]


def resource_path(relative: str | Path) -> Path:
    """定位打包随附的只读资源文件或目录。"""
    rel = Path(relative)
    if rel.is_absolute():
        return rel
    return (resource_root() / rel).resolve()


def bundled_skins_dir() -> Path:
    """返回内置轻量兜底皮肤根目录（app/pet_shell/bundled_skins）。"""
    return resource_path(Path("app") / "pet_shell" / "bundled_skins")
