"""方向 B · 事务化归档（M4 内核第三块）。

计划书 §6 的要求：
- 同盘 `rename` 优先，**跨盘默认拦截**；
- 批内任一步失败**自动回滚**已移动项；
- `archive_ledger` 记账，支持**一键 100% 还原**。

本模块只做文件系统层的事务，SQLite 账本落库由 M4 壳层接（`archive_ledger` 表已存在）。
"""
from __future__ import annotations

import os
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


def _reject_symlinks(path: Path) -> None:
    try:
        if path.is_symlink():
            raise ArchiveError(f"符号链接不支持归档：{path}")
        if path.is_dir():
            for child in path.rglob("*"):
                if child.is_symlink():
                    raise ArchiveError(f"符号链接不支持归档：{child}")
    except OSError as exc:
        raise ArchiveError(f"符号链接检查失败：{path}") from exc


def _move(src: Path, dst: Path, *, entry: Entry | None = None, status: str = "moved") -> None:
    if dst.exists():
        raise ArchiveError(f"目标已存在，拒绝覆盖：{dst}")
    if not same_volume(src, dst):
        raise CrossVolumeError(f"跨盘归档不支持：{volume_of(src)} → {volume_of(dst)}（{src.name}）")
    src.rename(dst)
    if entry is not None:
        entry.status = status


@dataclass
class ArchiveTransaction:
    """一次归档批次。`stage` 只做校验，`commit` 才真正动文件。"""

    entries: list[Entry] = field(default_factory=list)
    committed: bool = False

    def stage(self, src: Path | str, dst: Path | str) -> Entry:
        s, d = Path(src), Path(dst)
        if not s.exists():
            raise ArchiveError(f"源不存在：{s}")
        if d.exists():
            raise ArchiveError(f"目标已存在，拒绝覆盖：{d}")
        dst_key = os.path.normcase(str(d.resolve()))
        if any(os.path.normcase(str(e.dst.resolve())) == dst_key for e in self.entries):
            raise ArchiveError(f"重复归档目标，拒绝：{d}")
        if not same_volume(s, d):
            raise CrossVolumeError(f"跨盘归档默认拦截：{volume_of(s)} → {volume_of(d)}（{s.name}）")
        _reject_symlinks(s)
        self._reject_nesting(s, d)
        entry = Entry(src=s, dst=d, is_dir=s.is_dir())
        self.entries.append(entry)
        return entry

    def _reject_nesting(self, candidate: Path, destination: Path) -> None:
        """源与目标任意组合都不得存在父子关系，避免自复制和移动顺序冲突。"""
        c, d = candidate.resolve(), destination.resolve()
        if c == d or c in d.parents or d in c.parents:
            raise ArchiveError(f"同批次源/目标存在父子关系，拒绝：{c} 与 {d}")
        for e in self.entries:
            for existing, existing_label in ((e.src.resolve(), "源"), (e.dst.resolve(), "目标")):
                for new, new_label in ((c, "源"), (d, "目标")):
                    if existing == new:
                        raise ArchiveError(f"重复归档路径：{new}")
                    if existing in new.parents or new in existing.parents:
                        raise ArchiveError(
                            f"同批次{existing_label}/新{new_label}存在父子关系，拒绝：{existing} 与 {new}"
                        )

    # ---------- 执行 ----------
    def commit(self) -> list[Entry]:
        """按路径深度从深到浅移动；任一步失败立即回滚整批并抛错。"""
        if self.committed:
            raise ArchiveError("该批次已提交，不能重复执行")
        ordered = sorted(self.entries, key=lambda e: len(e.src.parts), reverse=True)
        try:
            for e in ordered:
                e.dst.parent.mkdir(parents=True, exist_ok=True)
                _move(e.src, e.dst, entry=e, status="moved")
                e.status = "moved"
        except Exception as exc:  # noqa: BLE001 - 失败必须回滚后抛出
            try:
                self.rollback()
            except Exception as rollback_exc:
                raise ArchiveError(f"归档失败且回滚异常（{type(rollback_exc).__name__}: {rollback_exc}）") from rollback_exc
            if not self.verify_restored():
                raise ArchiveError(f"归档失败且回滚未完成（{type(exc).__name__}: {exc}）") from exc
            raise ArchiveError(f"归档失败已回滚（{type(exc).__name__}: {exc}）") from exc
        self.committed = True
        return self.entries

    def rollback(self) -> int:
        """把 status=moved 的项按相反顺序移回。返回成功还原的条目数。"""
        restored = 0
        ordered = sorted(self.entries, key=lambda e: len(e.src.parts), reverse=True)
        for e in reversed(ordered):
            if e.status != "moved":
                continue
            if not e.dst.exists():
                raise ArchiveError(f"回滚源缺失：{e.dst}")
            e.src.parent.mkdir(parents=True, exist_ok=True)
            _move(e.dst, e.src, entry=e, status="rolled_back")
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
        for e in entries:
            if not e.dst.exists():
                raise ArchiveError(f"还原源缺失：{e.dst}")
        restored: list[Entry] = []
        try:
            ordered = sorted(entries, key=lambda e: len(e.src.parts), reverse=True)
            for e in reversed(ordered):
                e.src.parent.mkdir(parents=True, exist_ok=True)
                _move(e.dst, e.src, entry=e, status="restored")
                e.status = "restored"
                restored.append(e)
            if not all(e.src.exists() and not e.dst.exists() for e in entries):
                raise ArchiveError("还原终态校验失败")
        except Exception as exc:
            try:
                for e in reversed(restored):
                    e.dst.parent.mkdir(parents=True, exist_ok=True)
                    _move(e.src, e.dst, entry=e, status="moved")
                    e.status = "moved"
            except Exception as compensation_exc:
                raise ArchiveError(
                    f"还原失败且补偿异常（{type(compensation_exc).__name__}: {compensation_exc}）"
                ) from compensation_exc
            if not all(e.dst.exists() and not e.src.exists() for e in entries):
                raise ArchiveError(f"还原失败且补偿未完成（{type(exc).__name__}: {exc}）") from exc
            raise ArchiveError(f"还原失败已补偿（{type(exc).__name__}: {exc}）") from exc
        return len(restored)


def plan_moves(items: list[tuple[Path, str]], archive_root: Path, *, version_tag: str) -> list[tuple[Path, Path]]:
    """生成 (src, dst) 计划：archive_root/<项目名>/<version_tag>/<原目录名>。"""
    out: list[tuple[Path, Path]] = []
    for src, project in items:
        s = Path(src)
        out.append((s, Path(archive_root) / project / version_tag / s.name))
    return out
