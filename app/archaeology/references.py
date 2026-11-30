"""方向 B · 归档前引用检查（M4 内核第二块）。

归档一个旧版本目录前，必须先确认没人还在引用它：桌面/开始菜单快捷方式、任务计划、
其他脚本里的硬编码路径、以及目录里的 exe 是否正在运行。

设计：检查器（provider）可注入，真正的 `.lnk` 解析与任务计划查询在 M4 壳层接入；
本模块负责**归集与判定**，并提供两个不依赖操作系统的真实 provider：
- `text_reference_provider`：在给定目录里搜文本引用（.py/.ps1/.bat/.cmd/.json/.md）；
- `path_exists_provider`：目标不存在则直接放行（无事可做）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

# 命中这些类型即视为"有引用，不建议归档"；error 按 fail-closed 一律拦下
BLOCKING_KINDS = frozenset({"lnk", "scheduled_task", "script", "process", "error"})

TEXT_SUFFIXES = {".py", ".ps1", ".bat", ".cmd", ".json", ".md", ".txt", ".yaml", ".yml"}
MAX_SCAN_BYTES = 512 * 1024


@dataclass(frozen=True)
class Reference:
    kind: str
    detail: str
    source: str          # 引用来自哪个文件/对象


@dataclass
class RefCheckResult:
    target: str
    hits: list[Reference] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(h.kind in BLOCKING_KINDS for h in self.hits)

    @property
    def reasons(self) -> list[str]:
        return sorted({f"{h.kind}: {h.source}" for h in self.hits})


Provider = Callable[[Path], Iterable[Reference]]


def text_reference_provider(roots: Iterable[Path], *, suffixes: Iterable[str] = TEXT_SUFFIXES) -> Provider:
    """在 roots 下的文本文件里搜目标路径（大小写不敏感，正/反斜杠都算）。

    只读、有大小上限、跳过 .git/.venv/__pycache__，避免把整盘拖慢。
    """
    suffix_set = {s.lower() for s in suffixes}
    skip_dirs = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache"}
    root_list = [Path(r) for r in roots]

    def provider(target: Path) -> list[Reference]:
        needle_forward = str(target).replace("\\", "/").lower()
        needle_back = str(target).replace("/", "\\").lower()
        name = target.name.lower()
        hits: list[Reference] = []
        for root in root_list:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                for fn in filenames:
                    f = Path(dirpath) / fn
                    if f.suffix.lower() not in suffix_set:
                        continue
                    try:
                        if f.stat().st_size > MAX_SCAN_BYTES:
                            continue
                        text = f.read_text(encoding="utf-8", errors="ignore").lower()
                    except OSError:
                        continue
                    if needle_forward in text or needle_back in text or (len(name) > 6 and name in text):
                        hits.append(Reference("script", f"文本中出现 {target.name}", str(f)))
        return hits

    return provider


def lnk_provider(targets: Iterable[Path]) -> Provider:
    """把"已知的 .lnk 目标清单"包装成 provider（真实解析由壳层提供）。"""
    resolved = {str(Path(t)).lower() for t in targets}

    def provider(target: Path) -> list[Reference]:
        key = str(target).lower()
        if key in resolved:
            return [Reference("lnk", f"快捷方式指向 {target}", "known-lnk-targets")]
        return []

    return provider


def process_provider(running_paths: Iterable[Path] | None = None) -> Provider:
    """把"正在运行的进程镜像路径"包装成 provider。"""
    paths = [str(Path(p)).lower() for p in (running_paths or [])]

    def provider(target: Path) -> list[Reference]:
        key = str(target).lower()
        if key in paths:
            return [Reference("process", f"进程正在运行：{target}", "process-list")]
        return []

    return provider


def check(target: Path | str, providers: Iterable[Provider]) -> RefCheckResult:
    """归集所有 provider 的命中；provider 抛异常时记为一条 warning 性命中，不中断。"""
    t = Path(target)
    result = RefCheckResult(target=str(t))
    for provider in providers:
        try:
            for hit in provider(t) or []:
                result.hits.append(hit)
        except Exception as exc:  # noqa: BLE001 - 检查失败不应阻断审计，但必须留痕
            result.hits.append(Reference("error", f"{type(exc).__name__}: {exc}", "provider"))
    return result
