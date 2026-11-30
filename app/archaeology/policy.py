"""方向 B · 归档候选判定（M4 内核第四块）。

计划书 §6 的判定规则：
- **现行版** = 方向 A「可信」的最高版本；
- **回退点** = 上一个可信版本；
- **可归档候选** = 更低版本 **且** 已被取代 **且** ≥30 天未改 **且** 通过引用检查；
- 其余一律保留。

本模块只做判定，不动文件；执行由 `ledger.ArchiveTransaction` 负责。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app.archaeology import naming

ROLE_CURRENT = "current"
ROLE_ROLLBACK = "rollback"
ROLE_ARCHIVABLE = "archivable"
ROLE_KEEP = "keep"
ROLE_BLOCKED = "blocked"

DEFAULT_MIN_AGE_DAYS = 30


@dataclass(frozen=True)
class Candidate:
    name: str
    version_key: tuple[int, ...] = ()
    is_trusted: bool = False
    age_days: int = 0
    referenced: bool = False
    path: Path | None = None

    @classmethod
    def from_name(
        cls,
        name: str,
        *,
        is_trusted: bool = False,
        age_days: int = 0,
        referenced: bool = False,
        path: Path | None = None,
    ) -> "Candidate":
        info = naming.parse(name)
        return cls(name=name, version_key=info.key, is_trusted=is_trusted, age_days=age_days,
                   referenced=referenced, path=path)


@dataclass(frozen=True)
class Decision:
    candidate: Candidate
    role: str
    reasons: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.candidate.name


def decide(candidates: list[Candidate], *, min_age_days: int = DEFAULT_MIN_AGE_DAYS) -> list[Decision]:
    """给每个候选分配角色。返回顺序与输入一致，便于对账。"""
    if not candidates:
        return []

    trusted = [c for c in candidates if c.is_trusted]
    trusted_sorted = sorted(trusted, key=lambda c: c.version_key, reverse=True)
    current = trusted_sorted[0] if trusted_sorted else None
    rollback = trusted_sorted[1] if len(trusted_sorted) > 1 else None

    decisions: list[Decision] = []
    for c in candidates:
        if current is not None and c is current:
            decisions.append(Decision(c, ROLE_CURRENT, ["最高可信版本"]))
            continue
        if rollback is not None and c is rollback:
            decisions.append(Decision(c, ROLE_ROLLBACK, ["上一个可信版本，保留作回退点"]))
            continue

        reasons: list[str] = []
        if not c.is_trusted:
            reasons.append("未经方向 A 判定为可信")
        if current is not None and c.version_key >= current.version_key and c.is_trusted:
            reasons.append("版本不低于现行版")
        if c.referenced:
            decisions.append(Decision(c, ROLE_BLOCKED, reasons + ["存在引用（快捷方式/脚本/任务计划/运行中）"]))
            continue
        if c.age_days < min_age_days:
            reasons.append(f"未满 {min_age_days} 天（当前 {c.age_days} 天）")
            decisions.append(Decision(c, ROLE_KEEP, reasons))
            continue
        if not c.is_trusted:
            decisions.append(Decision(c, ROLE_KEEP, reasons))
            continue
        decisions.append(Decision(c, ROLE_ARCHIVABLE, ["更低版本 + 已取代 + 超期 + 无引用"]))
    return decisions


def summarise(decisions: list[Decision]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {ROLE_CURRENT: [], ROLE_ROLLBACK: [], ROLE_ARCHIVABLE: [], ROLE_KEEP: [], ROLE_BLOCKED: []}
    for d in decisions:
        out.setdefault(d.role, []).append(d.candidate.name)
    return out
