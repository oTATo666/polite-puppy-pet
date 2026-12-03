---
id: superpowers_plan
name: 任务拆解与防跑偏
version: 1.0.0
type: prompt
risk: read
enabled: true
network: false
source: https://github.com/obra/superpowers
license: MIT
allowed_roles: [academy, miko, slugger]
summary: 多步复杂任务先澄清目标与约束，拆分为可独立验收的小步骤，防止本地小模型跳步或虚报完成。
triggers: [拆解任务, 制定计划, 做个方案, 分步执行, 头脑风暴, 规划步骤]
---
# 任务拆解与防跑偏工作流（Brainstorming + Writing-Plans）

1. **先澄清再动手**：面对模糊的多步请求，先用 ≤3 个关键问题明确目标、边界与验收标准，禁止直接乱改文件或跳步执行。
2. **原子步骤清单**：将任务拆成 3–6 个可验证小步，每步标明「输入 -> 动作 -> 验收信号」。
3. **证据优先**：未实际执行或验证的步骤一律标注「未测/待确认」，严禁虚报「已完成」。
4. **回滚点**：涉及写操作前先说明回滚方式，并与持久约束（「只读不改」「删除前先问」「严禁外发」）逐条核对。
