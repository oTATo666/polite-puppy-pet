---
id: office_docs
name: 办公文档全家桶
version: 1.0.0
type: prompt
risk: read
enabled: true
network: false
source: https://github.com/anthropics/skills
license: Apache-2.0
allowed_roles: [academy, miko, slugger]
summary: 提炼 PDF/Word/Excel/PPT 重点，输出结构化文档大纲、公式建议与结论导向演示稿（替代旧版打印小课堂）。
triggers: [做PPT, 做个PPT, 整理文档, 总结PDF, Word排版, Excel公式, 写大纲]
---
# 办公文档处理工作流（PDF / DOCX / XLSX / PPTX）

1. **先读后写**：使用内置 `fs_read` 确认原始素材或用户要点，明确受众、页数/字数上限与核心结论。
2. **PPTX 演示稿**：采用「结论先行 -> 3–5 组论点页 -> 行动清单」结构，每页只留 1 个核心观点与 ≤4 条短要点，不拼接内联 HTML 打印页。
3. **DOCX / PDF**：按「背景 -> 关键发现 -> 风险与建议」分层排版；保留原始数据出处，不编造未核实数字。
4. **XLSX 表格**：优先给出可复算的动态公式（`SUM`/`XLOOKUP`/`IFERROR`）与校验列，而非写死计算结果。
5. **落盘边界**：如需写入本地文件，须限定在允许的输出目录并经用户确认。
