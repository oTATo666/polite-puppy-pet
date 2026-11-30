"""方向 B · 事务化归档（M4 内核第三块）。

计划书 §6 的要求：
- 同盘 `rename` 优先，**跨盘默认拦截**；
- 批内任一步失败**自动回滚**已移动项；
- `archive_ledger` 记账，支持**一键 100% 还原**。

本模块只做文件系统层的事务，SQLite 账本落库由 M4 壳层接（`archive_ledger` 表已存在）。
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


class ArchiveError(RuntimeError):
    pass


class CrossVolumeError(ArchiveError):
    pass


@dataclass
class Entry:
    src: Path
    dst: Path
    is_dir: bool
    status: str = "staged"      # staged / moved / rolled_back / restored


def volume_of(path: Path) -> str:
    """返回卷标识：Windows 取盘符，POSIX 取挂载点。"""
    p = Path(path).resolve()
    drive = os.path.splitdrive(str(p))[0]
    return drive.upper() if drive else os.sep


def same_volume(a: Path, b: Path) -> bool:
    return volume_of(a) == volume_of(b)


@dataclass
class ArchiveTransaction:
    """一次归档批次。`stage` 只做校验，`commit` 才真正动文件。"""

    entries: list[Entry] = field(default_factory=list)
    committed: bool = False
    allow_cross_volume: bool = False

    def stage(self, src: Path | str, dst: Path | str) -> Entry:
        s, d = Path(src), Path(dst)
        if not s.exists():
            raise ArchiveError(f"源不存在：{s}")
        if d.exists():
            raise ArchiveError(f"目标已存在，拒绝覆盖：{d}")
        if not self.allow_cross_volume and not same_volume(s, d):
            raise CrossVolumeError(f"跨盘归档默认拦截：{volume_of(s)} → {volume_of(d)}（{s.name}）")
        self._reject_nesting(s)
        entry = Entry(src=s, dst=d, is_dir=s.is_dir())
        self.entries.append(entry)
        return entry

    def _reject_nesting(self, candidate: Path) -> None:
        """同一批次里不允许"父目录 + 其子项"同时归档，否则回滚顺序会打架。"""
        c = candidate.resolve()
        for e in self.entries:
            other = e.src.resolve()
            if c == other:
                raise ArchiveError(f"重复归档同一路径：{candidate}")
            if other in c.parents or c in other.parents:
                raise ArchiveError(f"同批次存在父子关系，拒绝：{candidate} 与 {e.src}")

    # ---------- 执行 ----------
    def commit(self) -> list[Entry]:
        """按路径深度从深到浅移动；任一步失败立即回滚整批并抛错。"""
        if self.committed:
            raise ArchiveError("该批次已提交，不能重复执行")
        ordered = sorted(self.entries, key=lambda e: len(e.src.parts), reverse=True)
        try:
            for e in ordered:
                e.dst.parent.mkdir(parents=True, exist_ok=True)
                if e.is_dir:
                    shutil.move(str(e.src), str(e.dst))
                else:
                    e.src.rename(e.dst)
                e.status = "moved"
        except Exception as exc:  # noqa: BLE001 - 失败必须回滚后抛出
            self.rollback()
            raise ArchiveError(f"归档失败已回滚（{type(exc).__name__}: {exc}）") from exc
        self.committed = True
        return self.entries

    def rollback(self) -> int:
        """把 status=moved 的项按相反顺序移回。返回成功还原的条目数。"""
        restored = 0
        for e in reversed(self.entries):
            if e.status != "moved":
                continue
            if not e.dst.exists():
                continue
            e.src.parent.mkdir(parents=True, exist_ok=True)
            if e.is_dir:
                shutil.move(str(e.dst), str(e.src))
            else:
                e.dst.rename(e.src)
            e.status = "rolled_back"
            restored += 1
        self.committed = False
        return restored

    # ---------- 校验 / 还原 ----------
    def verify_restored(self) -> bool:
        """回滚或还原后调用：源全部回到原位、目标不再存在。"""
        return all(e.src.exists() and not e.dst.exists() for e in self.entries)

    @staticmethod
    def restore(entries: list[Entry]) -> int:
        """一键还原一个**已提交**批次（账本读回来后调用）。"""
        count = 0
        for e in reversed(entries):
            if not e.dst.exists():
                continue
            e.src.parent.mkdir(parents=True, exist_ok=True)
            if e.is_dir:
                shutil.move(str(e.dst), str(e.src))
            else:
                e.dst.rename(e.src)
            e.status = "restored"
            count += 1
        return count


def plan_moves(items: list[tuple[Path, str]], archive_root: Path, *, version_tag: str) -> list[tuple[Path, Path]]:
    """生成 (src, dst) 计划：archive_root/<项目名>/<version_tag>/<原目录名>。"""
    out: list[tuple[Path, Path]] = []
    for src, project in items:
        s = Path(src)
        out.append((s, Path(archive_root) / project / version_tag / s.name))
    return out
