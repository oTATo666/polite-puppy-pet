"""AG-8 契约 B · 外置记忆文件只读加载入口。

刻意放在 `spec.py` 之外：本模块含文件读取，不进入单档版同步区块，
以保持「同步区块绝不读写用户数据」的承诺。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from app.core.contract.spec import ContractViolation, contract_normalize_memory_document


def contract_load_memory_file(
    path: Any, *, now_ts: Optional[float] = None
) -> Tuple[List[Dict[str, Any]], int, List[str]]:
    """只读加载外置记忆文件，返回 (valid_items, skipped_count, warnings)。

    - 绝不写回、绝不创建备份或临时文件；
    - JSON 损坏与 IO 错误统一封装为 ContractViolation，不裸抛 JSONDecodeError / OSError。
    """
    try:
        with open(str(path), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ContractViolation(
            f"契约 B：记忆文件无法读取（{type(exc).__name__}）"
        ) from exc
    return contract_normalize_memory_document(raw, now_ts=now_ts)
