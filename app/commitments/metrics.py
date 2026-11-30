"""方向 C · 评测门槛与数据集切分（M5 内核第三块）。

计划书 §7：标注 80–100 封邮件，分**开发集/留出集**；起步门槛 **召回 ≥80%、精确 ≥60%**；
达不到就自动退化为"规则预筛 + 人工判定"，**绝不硬上不可靠模型**。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

MIN_RECALL = 0.80
MIN_PRECISION = 0.60


@dataclass(frozen=True)
class Metrics:
    tp: int
    fp: int
    fn: int
    recall: float
    precision: float
    f1: float
    evaluable: bool
    note: str = ""


@dataclass(frozen=True)
class Gate:
    ok: bool
    reasons: list[str]

    @property
    def decision(self) -> str:
        return "model" if self.ok else "degrade"


def evaluate(predicted: set[str], gold: set[str]) -> Metrics:
    """按集合计算召回/精确。空标注集不可评测（evaluable=False）。"""
    tp = len(predicted & gold)
    fp = len(predicted - gold)
    fn = len(gold - predicted)

    if not gold:
        return Metrics(tp, fp, fn, 0.0, 0.0, 0.0, False, "标注集为空，无法评测")

    recall = tp / (tp + fn)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    f1 = (2 * recall * precision / (recall + precision)) if (recall + precision) else 0.0
    return Metrics(tp, fp, fn, round(recall, 4), round(precision, 4), round(f1, 4), True)


def meets_gate(m: Metrics, *, min_recall: float = MIN_RECALL, min_precision: float = MIN_PRECISION) -> Gate:
    reasons: list[str] = []
    if not m.evaluable:
        return Gate(False, [m.note or "不可评测"])
    if m.recall < min_recall:
        reasons.append(f"召回 {m.recall:.0%} < 门槛 {min_recall:.0%}")
    if m.precision < min_precision:
        reasons.append(f"精确 {m.precision:.0%} < 门槛 {min_precision:.0%}")
    return Gate(not reasons, reasons or [f"召回 {m.recall:.0%} / 精确 {m.precision:.0%} 均达标"])


def split(items: list[str], *, holdout_ratio: float = 0.25, salt: str = "ppn-m5") -> tuple[list[str], list[str]]:
    """确定性切分：按 (salt+item) 的哈希排序，前 N 进留出集。

    用哈希而不是随机，保证同输入永远同切分——否则两次评测的数字不可比。
    """
    if not 0.0 < holdout_ratio < 1.0:
        raise ValueError("holdout_ratio 必须在 (0,1) 内")
    if not items:
        return [], []
    keyed = sorted(items, key=lambda x: hashlib.sha256(f"{salt}|{x}".encode()).hexdigest())
    n_holdout = max(1, int(round(len(keyed) * holdout_ratio)))
    n_holdout = min(n_holdout, len(keyed) - 1) if len(keyed) > 1 else 0
    return keyed[n_holdout:], keyed[:n_holdout]
