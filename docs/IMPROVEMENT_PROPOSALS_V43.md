# 《礼貌小狗 · 千逐 Next》v4.3 第二轮验收与改进提案

- **日期**：2027-01-01
- **确认主线仓库**：`D:\puppy\puppy桌宠\repo`（`origin`: `https://github.com/oTATo666/polite-puppy-pet.git`，分支 `main`，基线提交 `badd2e4` = `PolitePuppyNext 4.3.0`）

---

## 一、候选目录对比确认

| 目录 | 定位与现状 | 结论 |
| :--- | :--- | :--- |
| `D:\puppy\puppy桌宠\repo` | 完整 Git 主线仓库（v4.3.0，模块化 `app/` + `puppy_agent/` + `addons/super_pack/`，2027-01-01 仍在维护，472 条 pytest 回归基线全绿） | **唯一主线，本轮修缮与提交目标** |
| `D:\PuppyProject\puppy_unpacked` | 2026-12-05 旧版 3.36MB 单文件 `main.py` 解包快照，含个人画像/记忆文件（严禁入库或触碰） | 历史归档快照，非主线 |
| `D:\PuppyProject\Qianzhu_9B_Train` / `Qianzhu_SkillForge` | 千逐 9B 模型训练与技能锻造工程 | 关联训练仓，非桌宠本体 |
| `D:\PuppyProject\jinyan` | 非 Git 双脑实验工程 | 独立实验目录，非主线 |

---

## 二、本轮全功能实测验收摘要

- `python -m app.main --version` → `PolitePuppyNext 4.3.0` ✅
- `python -m app.main --check-config` → 皮肤包 `chibi_desk_v4` / `academy_static.webp` 校验通过 ✅
- `python -m app.main --nightly --dry-run` → 日报干跑预览正常生成 ✅
- `app/pet_shell/ui/*.js` 语法检查（`next_drawer.js` / `promise_tab.js` / `treppenwitz_tab.js`）→ 全部 `EXIT=0` ✅
- `skin_validator.validate_skin_pack(chibi_desk_v4)` → 0 errors / 0 warnings ✅
- `PetBridge` 端到端探针（隔离临时目录）：状态、切形态、台阶账本、承诺列表、曲库、聊天引导/切形态/妙然本地铁律、干跑预览、诊断接口均正常 ✅（无本地 F5-TTS 服务时 `pet_bark` 优雅降级返回 `ok=False`，符合预期）
- **实测发现的 4 项真实缺陷（已全部在本轮修复）**：
  1. `puppy_agent/plugins/memory.py`：在 `memory.db` 不存在时，`_search` / `_stats` 抛出未捕获 `FileNotFoundError`，`_forget` 直接 `sqlite3.connect` 导致崩溃或误建空库。
  2. `addons/super_pack/memory_store.py`：重复记忆触发 `merge_or_skip` 时仅跳过未强化已有记忆权重/访问次数；且未开启 SQLite WAL 模式。
  3. `app/pet_shell/ui/pet.html`：状态广播即使画面帧未变仍附带 `?v=Date.now()` 重刷 `img.src` 引发重复解码；`setPaused(true)` 隐藏气泡时未向 Python 同步 `bubble_visible: false`；右键菜单缺少 `Escape` 关闭快捷键。
  4. `app/pet_shell/ui/panel.html`：`sendChat()` 无防重入锁、无思考中反馈与异常兜底，输入框不支持 `Escape` 关闭 `/` 弹窗及 `ArrowUp` 回溯上一条消息。
- **冻结核验**：`puppy_agent/core/safety.py` 严格保持未改动（通过 `FROZEN_SHA256.json` 校验）。

---

## 三、四维度改进提案矩阵

### 3.1 已采用落地（低风险高收益）

| 维度 | 改动内容 | 涉及文件 | 收益 |
| :--- | :--- | :--- | :--- |
| **记忆** | `MemoryToolsPlugin` 缺库安全兜底（零崩溃、零误建空库） | `puppy_agent/plugins/memory.py` | 首次启动/空目录稳定可靠 |
| **记忆 / 性能** | `TriformMemoryHub` 启用 `PRAGMA journal_mode=WAL; synchronous=NORMAL`；`merge_or_skip` 重复记忆自动强化（`access_count + 1`、`importance + 0.05` 上限 `1.0`） | `addons/super_pack/memory_store.py` | 读写并发更顺畅，反复强调的偏好更抗衰减 |
| **性能 / 动画 / 交互** | `pet.html` 相同帧跳过重解码；暂停隐藏气泡同步 Python `bubble_visible=false`；新增 `Escape` 关右键菜单；新增微幅呼吸动画 `ppn-breathe`（幅度 ≤1.4%、位移 1px，严格落于 `SetWindowRgn` 内且遵守 `prefers-reduced-motion` 与 `#stage.paused`） | `app/pet_shell/ui/pet.html` | 显著减少 WebView2 解码抖动，待机更生动且无白边锯齿 |
| **交互** | `panel.html` 聊天防重入锁 + “千逐思考中…”临时气泡 + `try/catch/finally` 异常收口 + `Escape` 关闭指令浮层 + `ArrowUp` 回溯历史 | `app/pet_shell/ui/panel.html` | 杜绝连点重复发送与发送失败假死 |

### 3.2 仅提案暂不实施（高风险 / 需专项评审）

| 维度 | 提案内容 | 暂缓原因与风险 | 建议排期 |
| :--- | :--- | :--- | :--- |
| **交互 / 架构** | 本地千逐 9B **真流式分片输出 + 首句语音抢跑**管线（SSE/chunk 回调直推 WebView2） | 需重构 `ModelRouter` → `ChatEngine` → `PetBridge` → `voice_player` 异步线程模型，易引发气泡顺序错乱与并发写锁竞争 | 独立分支专项迭代 |
| **动画** | **骨骼动画 / 鼠标视线追踪 + 动态 `AlphaUnionMask` 实时重算** | 当前 `SetWindowRgn` 基于静态首帧透明蒙版；动态骨骼或大摆幅会导致高频重算蒙版、CPU 飙升与裁切锯齿 | 需先完成 DXGI/DirectComposition 透明方案评估 |
| **性能** | **SQLite 连接池化 + 启动期异步预热图谱 / FTS 索引** | 牵涉多线程共享连接生命周期与 Windows 下 `unlink`/备份锁冲突，需完整压测 | 随下次存储重构评审 |
| **记忆** | **本地轻量 ONNX 向量模型混合检索（BM25/trigram + Embedding）+ 矛盾事实自动合并** | 引入新模型权重与推理运行时（增加包体与内存占用），且自动覆写旧事实存在误伤风险 | 建议先做只读召回对比评测集后再决定 |
