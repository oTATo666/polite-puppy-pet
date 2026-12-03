# -*- coding: utf-8 -*-
"""语音分块器（批次 V · V2.1）。

纯函数模块：无 I/O、无全局状态。
将较长文本切成适合克隆 TTS 流水线合成的短块，首块尽快开口，后续块尽量饱满以保持语调连贯。
"""
from __future__ import annotations

import re

CHUNK_FIRST_MIN = 6
CHUNK_FIRST_HARD = 14
CHUNK_MAX = 24
CHUNK_TAIL_MIN = 4
CHUNK_TAIL_MERGE_MAX = 30
CHUNK_HARD_EXTEND_MAX = 6

# 句末与子句标点：切分时保留在前一块末尾
_PUNCT_RE = re.compile(r"[^。！？!?；;…\n，,、：:]+[。！？!?；;…\n，,、：:]*|[。！？!?；;…\n，,、：:]+")
_ASCII_TOKEN_CHAR = re.compile(r"[A-Za-z0-9.]")


def _safe_cut_index(text: str, target: int) -> int:
    """在 target 处硬切，但不得切断连续英文字母/数字/小数点（最多向后延伸 +6 字）。"""
    n = len(text)
    if target >= n:
        return n
    if target <= 0:
        return 0
    if _ASCII_TOKEN_CHAR.match(text[target - 1]) and _ASCII_TOKEN_CHAR.match(text[target]):
        end = target
        limit = min(n, target + CHUNK_HARD_EXTEND_MAX)
        while end < limit and _ASCII_TOKEN_CHAR.match(text[end]):
            end += 1
        return end
    return target


def _split_clauses(norm: str) -> list[str]:
    """按句末与子句标点切开，标点留在前一块末尾。"""
    parts = _PUNCT_RE.findall(norm)
    if not parts:
        return [norm] if norm else []
    # 若开头是纯标点，合并到前一块（或保留为首段）
    merged: list[str] = []
    for p in parts:
        if merged and re.fullmatch(r"[。！？!?；;…\n，,、：:]+", p):
            merged[-1] += p
        else:
            merged.append(p)
    return merged


def chunk_text(text: str) -> list[str]:
    """将文本无损切分为语音合成块。

    规则：
      1. 规范化空白；空串/纯空白 → []；
      2. 按句末/子句标点切开，标点留在前一块末尾；
      3. 首块从第一子句累加至 >=6 字；若前缀 >24 字则在第 14 字处硬切；
      4. 后续块贪心累加，单块 <=24 字；超长单段硬切；
      5. 硬切不切断连续英文字母/数字/小数点（最多向后延伸 +6 字）；
      6. 末块 <4 字且与前块合并后 <=30 字 → 并入前块；
      7. 无损："".join(chunks) == norm。
    """
    norm = re.sub(r"\s+", " ", str(text or "")).strip()
    if not norm:
        return []

    clauses = _split_clauses(norm)
    chunks: list[str] = []

    # 1) 构建首块
    first_buf = ""
    idx = 0
    while idx < len(clauses) and len(first_buf) < CHUNK_FIRST_MIN:
        first_buf += clauses[idx]
        idx += 1

    rest_clauses: list[str] = []
    if len(first_buf) > CHUNK_MAX:
        cut = _safe_cut_index(first_buf, CHUNK_FIRST_HARD)
        chunks.append(first_buf[:cut])
        rem = first_buf[cut:]
        if rem:
            rest_clauses.append(rem)
        rest_clauses.extend(clauses[idx:])
    else:
        chunks.append(first_buf)
        rest_clauses.extend(clauses[idx:])

    # 2) 后续块：贪心累加，单块 <= CHUNK_MAX
    buf = ""
    for clause in rest_clauses:
        if not clause:
            continue
        if buf and len(buf) + len(clause) <= CHUNK_MAX:
            buf += clause
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        # 处理单个超长子句
        seg = clause
        while len(seg) > CHUNK_MAX:
            cut = _safe_cut_index(seg, CHUNK_MAX)
            if cut <= 0:
                cut = CHUNK_MAX
            chunks.append(seg[:cut])
            seg = seg[cut:]
        buf = seg
    if buf:
        chunks.append(buf)

    # 3) 末块过短时并入前块
    if (
        len(chunks) >= 2
        and len(chunks[-1]) < CHUNK_TAIL_MIN
        and len(chunks[-2]) + len(chunks[-1]) <= CHUNK_TAIL_MERGE_MAX
    ):
        chunks[-2] = chunks[-2] + chunks[-1]
        chunks.pop()

    return chunks
