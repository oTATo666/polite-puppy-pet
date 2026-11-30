# 礼貌小狗 Next v4.2 — 现有任务检查报告

- 生成时间：2026-11-30（本机实测，非记忆复述）
- 仓库：`E:\polite_puppy_next\`（git main，无 remote，未 push）
- 主 venv：`E:\polite_puppy_next\.venv`（Python 3.10.11 / pytest 9.2.0 / Pillow 12.3.0）
- 检查方式：fresh `git log`/`status`、fresh `pytest -q`、程序化红线探针、真实交付包 `--verify` 实跑

---

## 一、总体结论

| 维度 | 结论 |
|---|---|
| 工单进度 | T0 → T0-B → T1 → T2 → T3 **全部完成并提交** |
| 测试套件 | **112 passed，0 skip，0 xfail**（25.48s） |
| 真实诺言 v1.5 交付包 | `--verify` 实测 **trusted · level 6**，L1–L5 全一致，零差异/零降级 |
| 红线合规 | 全部通过（冻结哈希 / 收件人锁死 / trust_env / 无 shell=True / 日志脱敏 / 纯内存验包） |
| 停损边界 | 止于 **T3（14 天价值停损点）**；T4–T9 预留未开工 |
| 工作树 | clean，44 个跟踪文件 |

**当前无未闭环的范围内缺陷。** 上一轮对抗审查发现的 O7（Markdown-only 交付产物缺失漏检）已修复并回归。

---

## 二、工单状态与提交链（fresh git log）

| 工单 | 提交 | 范围 | 测试数 | 状态 |
|---|---|---|---|---|
| T0 地基 | `dbdc117` | 配置/数据目录/日志/SQLite WAL/冻结 safety | 24 | ✅ |
| T0-B 素材 | `ba2f2ee` | rembg isnet-anime 离线抠图 → 3 张无损 WebP | 24 | ✅ |
| T1 采集 | `e8f7261` | 本机只读采集器 + 诺言 loopback 桥（trust_env=False） | 16 | ✅ |
| T2 夜间日报 | `9286fbb` | 业务窗口/幂等租约/确定性渲染/收件人锁死/补发/死人开关 | 14 | ✅ |
| T3 验包员 | `dff8d24` | 纯内存流式 L1–L6 + 四档结论 + 落库账本 | 21 | ✅ |
| T3 真实 schema 回归 | `1cc83b4` / `1b68df4` | 适配真实交付包结构 + O7 修复 | 13 | ✅ |

加固提交链（T3 自检）：`ebddc95`（干跑 persist 开关）→ `a17ff24`（清死参数）→ `322bc97`（清单路径归一化）→ `27f6655`（O5/O6 去重与备份隔离）→ `1cc83b4`（真实 schema）→ `1b68df4`（O7）。

完整 11 提交：`dbdc117 → ba2f2ee → e8f7261 → 9286fbb → dff8d24 → ebddc95 → a17ff24 → 322bc97 → 27f6655 → 1cc83b4 → 1b68df4`。

---

## 三、测试套件（fresh pytest -q）

```
112 passed in 25.48s
```

| 测试文件 | 用例数 |
|---|---|
| tests/test_t0_foundation.py | 24 |
| tests/test_t0b_skins.py | 24 |
| tests/test_t1_collectors.py | 16 |
| tests/test_t2_nightly.py | 14 |
| tests/test_t3_verifier.py | 21 |
| tests/test_t3_real_schema.py | 13 |
| **合计** | **112** |

T3 含 8 坏样本（外层改字节 / 内层改 1 字节锁定文件名 / 门禁数不符 / overall=false / 报告哈希篡改 / 无 evidence / 缺交付产物 / 嵌套压缩弹）+ 真实 schema 13 项自包含回归（复刻真实结构，不依赖 62MB 实物）。

---

## 四、红线自检（fresh 探针，逐项 Yes/No）

| 红线 | 实测 | 结论 |
|---|---|---|
| safety.py 冻结不改 | SHA-256 `f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41`，13,838 B，与 FROZEN_SHA256.json 逐字节一致；`.gitattributes` 对该文件 `-text` 锁字节 | **Yes** |
| config 绝不设收件人字段 | mail 配置键仅 `enabled/smtp_host/smtp_port/smtp_ssl`；`config._reject_recipient_fields` 主动拒绝 recipient/recipients/recipient_email 等；`send_daily_report(subject, html_body, cfg)` 无收件人参数 | **Yes** |
| 收件人锁死本人 | `mailer.py:29 recipient = account`，`sendmail(account, [recipient])`，代码层无第三方入口 | **Yes** |
| 127.0.0.1:7100 强制 trust_env=False | `config.py:53 "trust_env": False`；promise_collector 用 http.client 直连，不读系统代理 | **Yes** |
| 禁用 shell=True | 全仓 `.py` grep `shell\s*=\s*True` → **0 命中** | **Yes** |
| 日志严禁打印授权码/密钥/正文 | `logging_setup.py` 脱敏过滤器覆盖 sk-/ghp_/github_pat_/AIza/AKIA/xox/Bearer/JWT/私钥/password/token/api_key/授权码/验证码/口令，作用于 msg 与 args | **Yes** |
| 验包全程内存流式不落盘 | app/ grep `extractall`/`.extract(` → **0 命中**；`zipfile.ZipFile.open()` 分块 SHA | **Yes** |
| 无 torch/rembg/bria 进主程序 | app/ grep `import torch`/`import rembg`/`bria` → **0 命中**（rembg 仅在隔离工具 venv） | **Yes** |
| 数据目录外置 | 默认 `%LOCALAPPDATA%\PolitePuppyNext`，优先级 env > 程序同级 user_data > LOCALAPPDATA；绝不写 `_internal/` | **Yes** |
| 诺言数据不进模型提示词 | 夜间日报确定性渲染，诺言只读桥数据不进 LLM | **Yes** |

---

## 五、T0-B 素材产物（fresh PIL 实测）

目录：`E:\polite_puppy_next\user_data\skins\chibi_desk_v4\`

| WebP | 尺寸 | 模式 | 帧数 | 四角 alpha |
|---|---|---|---|---|
| academy_active.webp | 438×356 | RGBA | 30 | [0, 0, 0, 0] |
| miko_reading.webp | 399×361 | RGBA | 30 | [0, 0, 0, 0] |
| slugger_active.webp | 411×362 | RGBA | 30 | [0, 0, 0, 0] |

全帧四角 alpha 恒 0（透明背景正确），anchor_y=(h-4)/h（扣 4px pad，角色贴底，非写死 1.0）。源 3 张 GIF 哈希与 SPRITE_MAP.json 全吻合（640×360 / 30 帧 / 100ms / mode=P / 整帧重绘）。

---

## 六、T3 真实诺言 v1.5 交付包验证（fresh --verify 实跑）

输入：`C:\Users\Na-Liu-PC2\Downloads\Promise_v1.5_PR-P5-13a_完整交付与验收包.zip`
（62,642,429 B 压缩 / 121,482,128 B 解压 / 4026 成员 / 最大压缩比 22.6:1）

```
verdict = trusted   level_reached = 6
L1 6/6 · L2 10/10 · L3 31/31 · L4 126/126 · L5 e2ad9568
differences = 0   downgrade_reasons = 0   warnings = 0
package_sha256 = 7450cc8d606308d2507d1dbee3b53046c24566229c537fdd8a4a9861c4005a03
```

CLI 端到端实跑（`python -m app.main --verify <真实包>`，独立 data_dir）：**EXIT_CODE=0**，输出「可信（trusted） level=6」+ 固定免责声明 + 账本 `E:\tmp\ppn_report_cli_ud\ledgers\verify_result_1.json`。函数级与 CLI 级两路实测一致。

真实结构适配要点：单一中文顶层文件夹 + 编号子目录；验收报告为 Markdown（`_parse_md_report` 解析「五、主要产物 SHA256 清单」10 行）；evidence gates 为 dict（31 具名门禁）；`timestamps=null` 改用 generated_at_utc；`inner_source_package=null` 时按 `*dev_src*.zip` glob 发现内层包（127 文件，126 checked 按 `promise_v1.5_dev_src/` 前缀解析）；3 份 SHA256SUMS 取最浅交付清单。O7 以 checked_files_sha256 为应用内部源码权威清单判别 L2 缺失（17 锁定文件全在 checked → 归 L4；10 交付产物全不在 checked → L2）。

---

## 七、T2 计划脚本（fresh 存在性）

| 脚本 | 大小 |
|---|---|
| scripts/register_task.ps1 | 2,992 B |
| scripts/unregister_task.ps1 | 806 B |

双触发 / Interactive / 电池允许 / 15min / 禁唤醒；程序不自动改调度（需用户手动注册）。

---

## 八、未验证项 / 开放项（如实列出）

| 编号 | 项 | 性质 | 处置 |
|---|---|---|---|
| O2 | PS 计划脚本未在真实任务计划程序执行；keyring/SMTP/winotify 未对接真实服务（测试用 mock/FakeSMTP） | **用户侧本机抽检** | 命令已提供，待用户实跑 |
| O8 | `app/main.py:20` 的 `--now` 被解析但 main() 从不消费（nightly 仅用 report_date/dry_run）；全仓无脚本/测试传它 | **纯 cosmetic，零行为影响** | help 已注明「CLI 调用本身即立即执行」，属手动触发别名；是否删除留用户定 CLI 表面，未擅自改 |
| — | Python 3.10 已于 2026-10 结束安全支持；协议锁「3.10+」，本机 3.10.11 | **锁定决策** | 是否上 3.11+ 留用户拍板，未擅自升级 |
| — | Promise 合并/升级提案（github.com/oTATo666/promise-hybrid-lite） | **parked** | 仅提案，未确认不恢复 |
| — | T4–T9 | **超出 14 天停损边界** | 预留未开工，需工单批准 |
| — | voice-clone-env 本机未定位；Ollama 未检测到；诺言 Core :7100 离线 | 环境 | T0–T3 不依赖，正好测降级 |

---

## 九、结论与下一步

范围内（M0→M1→M2，T0→T3）施工已**全部完成、提交、验证通过**，红线全合规，真实交付包验收全一致，无未闭环缺陷。项目处于**干净、已验证的停损边界**。

**范围限定**：当前仅含采集 / 夜间日报 / 验包三条后台链路，不含桌面宠物壳层，M3 前不可作为桌面宠物运行。"全部完成"指 T0–T3 后台链路工单，不等于产品可作为桌面宠物使用。

后续动作均属用户决策点，不在自主施工范围：
1. O2 真实服务本机抽检（用户实跑 PS 脚本 / keyring / SMTP / winotify）。
2. Python 版本是否升级（锁定决策）。
3. T4–T9 是否开工（需新工单批准，超出停损点）。
4. Promise 合并提案是否恢复（parked，需确认）。