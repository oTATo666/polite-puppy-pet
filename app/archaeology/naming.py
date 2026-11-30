"""方向 B · 版本命名解析（M4 内核第一块）。

只做"从文件名/目录名里读出这是哪个版本、要不要人来确认"，**不移动任何文件**——
归档动作属后续工单，且必须带事务撤销账本。

规则来自计划书 §6：
- `v\\d+([._]\\d+)*`（v29 / v2.9 / v4.2.1）
- `V\\d+_\\d+`（V29_5）
- `p\\d+`（p5 / p6）
- `PR-P\\d+-\\d+[a-z]?`（PR-P5-13a）
- 日期 `20\\d{6}`（20261130）
- 类别词：dev_src / release / onedir / win64 / 交付与验收包 / 总计划书
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

VERSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 注意：不能用 \b —— 中文与下划线都被视为 \w，`v29` / `20261130` 前接 `_` 时边界不成立。
    ("pr", re.compile(r"(?<![A-Za-z0-9])PR-P(\d+)-(\d+)([a-z]?)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("v_underscore", re.compile(r"(?<![A-Za-z0-9])V(\d+)_(\d+)(?![0-9])")),
    ("v", re.compile(r"(?<![A-Za-z0-9])v(\d+(?:[._]\d+)*)(?![0-9])", re.IGNORECASE)),
    ("p", re.compile(r"(?<![A-Za-z0-9])p(\d+)(?![0-9])", re.IGNORECASE)),
    ("date", re.compile(r"(?<![0-9])(20\d{6})(?![0-9])")),
)

CATEGORY_WORDS = ("dev_src", "release", "onedir", "win64", "交付与验收包", "总计划书", "测试包", "素材包")
DOC_SUFFIXES = {".md", ".txt", ".pdf", ".doc", ".docx"}


@dataclass(frozen=True)
class VersionInfo:
    raw: str
    kind: str                     # pr / v_underscore / v / p / date / none
    numbers: tuple[int, ...] = ()
    suffix: str = ""              # PR 的字母尾（13a 的 a）
    is_document: bool = False
    categories: tuple[str, ...] = ()
    needs_confirm: bool = False   # 无版本号 → 标"需你确认"
    key: tuple[int, ...] = field(default=())

    @property
    def is_versioned(self) -> bool:
        return self.kind != "none"


def _is_calendar_date(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def parse(name: str) -> VersionInfo:
    """解析单个名字（文件名或目录名，可带路径，只看最后一段）。"""
    base = str(name).replace("\\", "/").rstrip("/").split("/")[-1]
    lower = base.lower()
    is_doc = any(lower.endswith(s) for s in DOC_SUFFIXES)
    cats = tuple(c for c in CATEGORY_WORDS if c.lower() in lower)

    for kind, pattern in VERSION_PATTERNS:
        m = pattern.search(base)
        if not m:
            continue
        if kind == "pr":
            major, minor, suffix = int(m.group(1)), int(m.group(2)), m.group(3) or ""
            return VersionInfo(base, "pr", (major, minor), suffix, is_doc, cats, False,
                               (999, major, minor, 0 if not suffix else ord(suffix[0])))
        if kind == "v_underscore":
            major, minor_raw = int(m.group(1)), m.group(2)
            if len(minor_raw) == 8 and minor_raw.startswith("20"):
                if not _is_calendar_date(minor_raw):
                    return VersionInfo(base, "none", (), "", is_doc, cats, True, (0, 0, 0, 0))
                return VersionInfo(base, "v_underscore", (major,), "", is_doc, cats, False,
                                   (300 + major, 0, 0, 0))
            return VersionInfo(base, "v_underscore", (major, int(minor_raw)), "",
                               is_doc, cats, False, (300 + major, int(minor_raw), 0, 0))
        if kind == "v":
            raw_version = m.group(1)
            parts = re.split(r"[._]", raw_version)
            date_suffix = re.search(r"_(20\d{6})$", raw_version)
            if date_suffix:
                if not _is_calendar_date(date_suffix.group(1)):
                    return VersionInfo(base, "none", (), "", is_doc, cats, True, (0, 0, 0, 0))
                parts.pop()
            nums = tuple(int(x) for x in parts)
            padded = nums + (0,) * (3 - len(nums))
            return VersionInfo(base, "v", nums, "", is_doc, cats, False, (200 + padded[0], padded[1], padded[2], 0))
        if kind == "p":
            return VersionInfo(base, "p", (int(m.group(1)),), "", is_doc, cats, False,
                               (100 + int(m.group(1)), 0, 0, 0))
        if kind == "date":
            d = m.group(1)
            if not _is_calendar_date(d):
                continue
            return VersionInfo(base, "date", (int(d),), "", is_doc, cats, False,
                               (400, int(d), 0, 0))

    return VersionInfo(base, "none", (), "", is_doc, cats, needs_confirm=True, key=(0, 0, 0, 0))


def rank(infos: list[VersionInfo]) -> list[VersionInfo]:
    """按版本高低排序（未知版本排最后，且保持相对顺序）。"""
    return sorted(
        infos,
        key=lambda i: (i.needs_confirm, i.key, "" if i.needs_confirm else i.raw.casefold(), "" if i.needs_confirm else i.raw),
        reverse=False,
    )


def newest(infos: list[VersionInfo]) -> VersionInfo | None:
    known = [i for i in infos if i.is_versioned]
    if not known:
        return None
    return max(known, key=lambda i: (i.key, i.raw.casefold(), i.raw))
