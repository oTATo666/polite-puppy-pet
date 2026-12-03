# -*- coding: utf-8 -*-
"""HybridTriform 超级模式独立扩展包入口（由本体 super_slot.py 动态加载）。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from hybrid_engine import HybridTriformEngine  # noqa: E402


def create_super_engine(data_dir: Path, manifest: dict[str, Any]) -> HybridTriformEngine:
    return HybridTriformEngine(data_dir, manifest)
