---
id: file_organizer
name: 文件与票据整理
version: 1.0.0
type: prompt
risk: read
enabled: true
network: false
source: https://github.com/ComposioHQ/awesome-claude-skills
license: MIT
allowed_roles: [academy, miko, slugger]
summary: 扫描桌面或下载目录、识别重复文件与票据信息，先输出只读整理清单与规范重命名建议。
triggers: [整理文件, 整理桌面, 整理下载, 票据整理, 发票汇总, 重复文件]
---
# 文件与票据整理工作流（只读优先）

1. **只读探查**：先调用内置 `fs_list` 与 `fs_read` 扫描目标目录，统计文件类型、大小与疑似重复项；严禁未经确认直接移动、覆盖或删除任何文件。
2. **分类建议**：按「文档 / 图片 / 票据发票 / 压缩包 / 临时清理」归类，给出清晰的「原文件名 -> 建议命名（YYYY-MM-DD_类别_摘要）」对照表。
3. **票据抽取**：遇到 PDF 或截图发票，提取日期、商户、金额、税号（脱敏展示）并输出可直接粘贴的 CSV 汇总行。
4. **二次确认**：所有写盘、重命名或删除步骤必须列出完整清单并等待用户明确确认后再执行。
