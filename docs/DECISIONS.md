# 决策记录（DECISIONS / ADR）

礼貌小狗 Next v4.2 独立项目的锁定决策与待拍板事项。每条标注状态，避免跨会话重复追问。

---

## ADR-001 · 主 venv Python 版本锁 3.10（已 EOL），是否升 3.11+ 待用户拍板

- **状态**：**已实测具备升级条件（2026-11-30），待用户批准执行**（OPEN）
- **2026-11-30 实测补充**：
  - 本机已装 Python 3.12.10；以 `requirements.txt` + `requirements-dev.txt` 建独立 venv（`tools\.venv312`），**未改一行代码**：
    - `pytest -q tests/` → **120 passed**（3.10: 37s / 3.12: 59s）
    - 真实包 `--verify` → `trusted · level 6`，L1 6/6 · L2 10/10 · L3 31/31 · L4 126/126 · L5 `e2ad9568`，与 3.10 完全一致
  - 结论：主程序 venv 可平滑升到 3.12；音频 worker 仍留 3.10（保护 `torch cu128`），两者本就隔离。
  - 待办：升级后需重钉 `requirements.txt` 版本、复验 PyInstaller 打包（M7）、更新协议 §15.2 环境条款。
- **日期**：2026-11-30（T3-F D-3 记录）
- **背景**：
  - 施工方案与审核协议锁定运行环境为「Python 3.10+」；本机主 venv `E:\polite_puppy_next\.venv` 实测 Python 3.10.11。
  - Python 3.10 已于 2026-10 结束官方安全支持（EOL），不再收安全补丁。
  - 主 venv 依赖：pytest 9.2.0 / keyring 25.7.0 / winotify 1.1.0 / Pillow 12.3.0（钉版本）；无 torch/rembg/numpy。
  - 抠图工具 venv `E:\polite_puppy_next_tools\.venv-sprite`（rembg/onnxruntime/numpy/Pillow）独立隔离，不受主 venv 版本影响。
- **决策（当前）**：维持 3.10.11，**未擅自升级**。协议锁「3.10+」属锁定决策，施工方不单方面变更。
- **待拍板选项**：
  1. 维持 3.10.11（接受 EOL 风险，本机离线本地优先场景暴露面有限）。
  2. 升级主 venv 至 3.11+（需重验全部依赖兼容性与 115 测试，重钉 Pillow 等版本，更新协议环境条款）。
- **影响范围**：若升级，需重跑全套测试 + 真实包 `--verify` 复验 + 更新 requirements 与协议环境锁定条款；工具 venv 可独立评估。
- **备注**：本条仅记录待决，不构成升级授权。升级须用户明确批准并另立工单。

---

## ADR-002 · 工作区统一迁至 `E:\ppn_workspace`（去绝对路径硬编码）

- **状态**：已执行（2026-11-30）
- **背景**：迁移前工作物散落在 4 个平级目录（`E:\polite_puppy_next`、`_tools`、`_materials`、`_backup`）+ 桌面 + `E:\tmp`，并存在 1 处代码硬编码绝对路径（`scripts/import_sprite.py` 的 `DEFAULT_MATERIALS`）。
- **决策**：
  1. 统一为单一工作区 `<workspace>/{repo,materials,tools,backup,artifacts,user_data}`。
  2. `DEFAULT_MATERIALS` 改为相对工作区推导（`REPO_ROOT.parent/materials`），支持 `PPN_MATERIALS_DIR` 覆盖；**代码内不再出现任何绝对路径**。
  3. 新增 `_ensure_model_home()`：权重存在时自动把 `U2NET_HOME` 指向 `<workspace>/tools/models`，消除"权重放错位置 → rembg 静默重下 176MB"的坑。
  4. 运行期数据由 `%LOCALAPPDATA%\PolitePuppyNext` 迁入 `<workspace>/user_data`（命中 `paths.py` 的"同级 user_data 优先"规则），旧目录保留改名不删除。
- **影响**：HEAD 由 `c444a84` 前进一个提交；`t3-stop-loss` tag 仍指向 `1b68df4`，历史边界不变。
- **验证**：迁移后全量 `pytest` 115 passed；工具 venv 迁移后可正常 `import rembg`。

---

## ADR-003 · 计划任务脚本必须 UTF-8 with BOM，且工作目录需按 exe 类型判定

- **状态**：已执行（2026-11-30）
- **发现方式**：迁移后对 `scripts/*.ps1` 做静态语法解析，两个脚本**全部解析失败**（`意外的标记` / `字符串缺少终止符`）。
- **根因**：
  1. 两个脚本均为 **UTF-8 无 BOM**。Windows PowerShell 5.1 对无 BOM 的 UTF-8 按系统 ANSI（GBK）读取，中文注释变乱码并破坏字符串边界 → 语法错误。这是"O2 未真机执行"一直没暴露的部署陷阱。
  2. `register_task.ps1` 的 `$workDir = Split-Path -Parent $exeFull`：当 `-ExePath` 指向 `.venv\Scripts\python.exe`（开发期用法）时，工作目录会落在 `.venv\Scripts`，`python -m app.main` 直接 `ModuleNotFoundError: app`——**任务能注册成功但每次执行必失败**。
  3. `.EXAMPLE` 仍写迁移前的 `E:\polite_puppy_next\.venv\...`。
- **决策**：
  1. 两个 `.ps1` 改存为 **UTF-8 with BOM**（`\xEF\xBB\xBF` 前缀），保留 LF 行尾。
  2. `$workDir` 改为按 exe 名判定：`python.exe`/`pythonw.exe` 回溯三级到仓库根并校验 `app\main.py` 存在，否则抛错；打包 exe 仍取所在目录。
  3. `.EXAMPLE` 路径更新为 `E:\ppn_workspace\repo\.venv\Scripts\python.exe`。
- **回归守卫**：`tests/test_t2_nightly.py` 新增 2 条——BOM 与旧路径检查、workdir 回溯逻辑检查。测试总数 115 → **117**。
- **验证**：`[Parser]::ParseFile` 对两脚本均返回零错误。

---

## ADR-004 · 干跑不得写入 `scheduler_runs.status='success'`（会静音死人开关）

- **状态**：已执行（2026-11-30）
- **发现方式**：迁移后跑一次 `--nightly --dry-run`，随后 `--check-task` 的结论从「健康告警：从未有成功日报」变成「正常」，与事实（真实定时任务从未运行）矛盾。查库确认 `scheduler_runs` 新增一行 `status=success`。
- **根因**：`run_nightly()` 在 dry_run 分支前就 `health.start_run()`，dry_run 分支又 `finish_run(..., "success")`；而 `check_health()` 只认 `status='success'` 的最新记录。
- **影响**：用户只要手动跑过 `--dry-run`（联调期极常见，甚至每日跑），26 小时死人开关就被永久静音——**这恰好掩盖了"定时任务根本没注册成功"这一最需要被告警的场景**。
- **决策**：
  1. dry_run 分支改为 `finish_run(..., "dry_run")`。
  2. `check_health()` 维持只认 `success`，故 `dry_run` 不再计入。
  3. 已污染的存量行（`user_data/puppy.db` 中 id=1）就地更正为 `dry_run`。
- **回归守卫**：`test_dry_run_does_not_silence_deadman_switch`——干跑后断言 `status=='dry_run'` 且 `check_health().alert is True` 且 reason 仍为「从未有成功日报」。测试总数 115 → **118**。

---

## ADR-005 · `scheduler_runs.mode` 结构化隔离运行模式（v4.3 修订第 2 条）

- **状态**：已执行（2026-11-30）
- **背景**：ADR-004 只把 dry_run 的状态值改掉，仍属"改值"而非"改结构"。今后任何新模式（manual / 补跑 / 未来 T4+ 的即时触发）都可能再次污染健康判定。
- **决策**：
  1. 迁移 `0002_scheduler_mode.sql`：`scheduler_runs` 增 `mode TEXT NOT NULL DEFAULT 'nightly'` + `(mode,status,finished_at)` 索引。
  2. `health.start_run(conn, *, mode=HEALTH_MODE)`；`nightly` 按是否干跑传 `nightly`/`dry_run`。
  3. `check_health()` 只统计 `mode='nightly' AND status='success'`。任何新增模式都默认不计入。
  4. 存量行按 `status='dry_run'` 回填 `mode='dry_run'`。
- **配套原则（v4.3 §10 新增）**：凡会写状态的命令，测试必须对数据库做**前后全表快照**，断言除目标表外零变化。
- **回归守卫**：
  - `test_dry_run_writes_only_scheduler_runs`（全表快照，只允许 scheduler_runs 多一行）
  - `test_health_counts_only_nightly_success`（dry_run / manual 均不解除告警，真实 nightly 才解除）
- **迁移影响**：`user_version` 1 → 2；`test_init_db_creates_all_t0_tables` 改为断言"等于迁移文件数"而非硬编码 1。

---

## ADR-006 · M3 采取「内核先行、壳层后装」，壳层推迟到 14 天停损评审之后

- **状态**：已执行（2026-11-30）
- **背景**：M3 估 5–6 天，且计划书 §12 把它排在「★评审点 1（连续使用 14 天）」之后；当前 M2 刚达标、首夜尚未发生。
- **决策**：
  1. 先做与壳层无关、可无头验证的内核：`geometry`（八向缩放/跨屏可见性）、`state`（热替换/混搭/降级/拖入导入）、`hotkeys`（候选回退）、`shell`（装配 + GUI 惰性探测）。
  2. 壳层（pywebview 双窗、pystray 托盘、指令条）**暂不安装依赖、不写 UI**：观察期内更换运行环境会污染「连续 7 夜 0 漏发」的判定口径；且壳层必须人眼验收。
  3. `shell.py` 模块层禁止 import GUI 包，只用 `importlib.util.find_spec` 探测；缺依赖时 `start()` 返回 `degraded=True` 而非抛异常。
- **理由**：M3 最容易出错的是几何与状态（拖拽方向、双屏热插拔、形态混搭、缺损降级），这些都能用断言锁死；UI 本身反而是薄层。
- **影响**：测试 121 → **171**；`app/pet_shell/` 仍无任何 GUI 依赖，主 venv 未被改动（观察期安全）。
- **备注**：本决策不改变里程碑判定——M3 仍视为未开工，仅为备料。

---

## ADR-007 · 跨盘归档一律拦截（不做复制删源）

- **状态**：已执行（2026-11-30）
- **背景**：`cc15323` 曾引入 `allow_cross_volume` 显式放行 + 临时副本 + 落地后删源。独立复审指出：跨盘只能「复制 + 删源」，**两步都不可原子化**——复制中途失败会留半份目标，删源失败会双份并存，回滚同样非原子。
- **决策**：删除显式放行开关；`_move()` 对跨盘一律抛 `CrossVolumeError`，同盘仍走 `rename`。测试同步删除 `allow_cross_volume` 用例，新增 symlink、嵌套目标、还原补偿等边界用例（M4 由 45 增至 **60** 条）。
- **勘误**：该改动是外部复审在本地完成的，经由 `a77896e`（提交消息为「清理重复测试定义」）被 `git add -A` 一并提交，**提交消息与实际内容不符**。历史不改写，以本 ADR 为准。
- **影响**：任何文档中以 `allow_cross_volume=True` 描述「现行能力」的表述全部作废；跨盘归档不再是可选能力。
- **证据**：真实 C:→E: 归档触发 `CrossVolumeError`（审查实测，本机复现）。

---

## 已锁定决策（不再追问）

- **safety.py 冻结**：`puppy_agent/core/safety.py` SHA-256 `f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41`（13,838 B），冻结禁改；任何修改须先经工单批准并更新 `FROZEN_SHA256.json`。
- **收件人结构性锁死**：config 绝不设收件人字段（`_reject_recipient_fields` 主动拒绝）；日报恒发 keyring SMTP 登录账号本人，强制 TLS。
- **诺言数据不进模型**：夜间日报确定性渲染，诺言只读桥数据绝不进任何 LLM 提示词。
- **验包纯内存**：全程 `zipfile.ZipFile.open()` 流式，零落盘解压。
- **停损边界**：止于 T3（14 天价值停损点）；T4–T9 预留，须新工单批准方可开工。
- **Promise 合并提案**：parked，仅提案，未确认不恢复。