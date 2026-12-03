"""AG-4a 诺言只读协同桥（Promise Read-Only Bridge）。

本包仅实现只读感知（探活、待审批卡片、额度摘要、阈值偏好、实时任务），
严禁被 `puppy_agent/` 导入，严禁将数据注入任何 LLM 提示词。
"""
from __future__ import annotations
