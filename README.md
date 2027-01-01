# 礼貌小狗 · 千逐 Next（PolitePuppyNext）

> 一只安静蹲在 Windows 桌面角落、默认全程不出网的电子伙伴。
> 版本：**v4.3.0**（2026-12-27）· 平台：Windows 10/11 · 运行时：Python 3.10 + pywebview / WebView2 · 许可证：MIT

仓库 `main` 分支自 v4.3.0 起为 **Next 主线**（由旧版 v2.9 / v4.x 重构演进而来）；历史 v1.1（单文件 `main.py` 版）仍保留在标签 [v1.1](https://github.com/oTATo666/polite-puppy-pet/releases/tag/v1.1) 与 [v1.0](https://github.com/oTATo666/polite-puppy-pet/releases/tag/v1.0) 中，可随时查阅。

## 它是什么

桌面上的一只透明立绘小狗 + 一个独立聊天面板：点它说话，它会用本地千逐 9B 模型（或内置本地大脑）回你，记住你提过的事，能调用受安全约束的工具，能读 Promise 工作台状态、整理承诺与日报，还能用克隆音色唱歌 / 朗读。所有数据都在本机 `user_data/`，不默认联网、不上传云端。

## Next v4.x 功能

| 模块 | 能力 |
| :--- | :--- |
| **透明桌宠壳层**（M3） | pywebview 双窗（透明立绘窗 + 聊天面板）、无边框拖拽、八向缩放、`AlphaUnionMask` 逐像素命中 / 点击穿透、多显示器 DPI、全局热键、托盘、玻璃拟态（liquid glass）皮肤、内置皮肤热替换 |
| **本地大脑 + 千逐 9B** | 默认 `qianzhu-9b-stage2-v2:latest`（Ollama `127.0.0.1:11434`，`num_ctx=6144`，`temperature=0.6`）；未启动模型时自动降级到 `legacy_v29` 本地大脑；云端仅作可选兜底（`PUPPY_API_KEY` 环境变量，不落盘） |
| **Agent 2.0**（`puppy_agent/`） | 规划 / 执行分离、步数与时长预算防循环、LOW / MEDIUM / HIGH 风险分级与一次性确认令牌、插件信任清单 + 篡改自动卸载、`safety.py` 冻结哈希门禁 |
| **内置插件** | `assistant`、`filesystem`（沙盒越界需确认）、`memory`、`messenger`、`pc_control`、`treppenwitz`、`triform_persona_memory`；`addons/super_pack` 混合引擎与 FTS5 trigram 记忆库 |
| **语音** | 点击说话、隐藏式 F5-TTS 本地克隆音色服务（2 级 / 3 级语音链）、WebView2 外置语音包、MCI 本地播放器、语音热身与流式回复优化 |
| **Promise 桥** | 只读轮询（`trust_env=False` 直连 `127.0.0.1:7100`）+ 受控写桥 + 写入审计日志 `audit_log` + 对账器 `reconciler` + 面板 `promise_tab` / `treppenwitz_tab` |
| **承诺 / 日报 / 验包** | 只读 IMAP 邮件预筛与相对日期抽取、夜间日报（幂等租约 / 补发重试 / 死人开关）、交付包验收 L1–L6（内存流式，零落盘解压） |
| **平台 Hub** | 多平台连接器 + 可选只读状态 API `:7205`（`app/platform_hub/status_server.py`） |
| **发布工程** | PyInstaller onedir + PE 版本信息 4.3.0.0 + `--noupx`；`deploy_release.ps1` / `verify_release.py` 发布自验；计划任务 `scripts/register_task.ps1` |

### v4.3.0 变化（相对 v4.2）

- 默认模型切换为 **千逐 9B stage2-v2**：`max_tokens` 2048（闲聊 128）、`num_ctx` 6144、`top_p=0.95 / top_k=20`、超时 60s、`keep_alive=15m`。
- 模型路由 `puppy_agent/core/model_router.py` 增强：主模型参数与降级链统一收口，语音回复链路提速。
- 立绘命中区 `hit_region.py`、壳层 `runtime.py` / `win32_hotkey.py` / `voice_player.py` 交互与性能优化；新增回归测试 `tests/test_v43_qianzhu9b_and_perf.py`。

### v4.0 – v4.2 回顾

- 桌面宠物双窗壳层、八向缩放、透明穿透、多显示器 DPI、玻璃主题。
- 4 标签设置页、默认开启的日常 PC 控制、自由文本 TTS 兜底。
- Treppenwitz 插件、Promise 写桥与陪伴面板、WebView2 存储跨重启持久化。
- 迁移助手与诊断门禁、语音热身优化、发布部署脚本。

## 目录结构

```text
.
├─ app/
│  ├─ main.py                 # 入口：CLI（--version/--check-config/--nightly/--verify…）与双窗 GUI
│  ├─ core/                   # 配置、SQLite、路径、密钥（keyring）、备份、资源
│  ├─ pet_shell/              # 桌宠壳层：bridge / runtime / shell / hit_region / skin / voice
│  │  ├─ ui/                  # pet.html / panel.html / next_drawer.js / liquid_glass.css
│  │  ├─ bundled_skins/       # 内置皮肤包
│  │  └─ defaults/            # 默认 PuppyAgent.config.json
│  ├─ promise_bridge/         # Promise 只读轮询 / 写入桥 / 审计 / 对账
│  ├─ platform_hub/           # 多平台 Hub 与只读状态 API
│  ├─ assistant/              # 事件日志、日报、通知、夜间调度
│  ├─ commitments/            # 邮件预筛、日期抽取、承诺账本
│  ├─ archaeology/            # 版本命名解析、引用检查、归档账本
│  └─ audio/                  # 播放调度、MCI 播放器、素材清单
├─ puppy_agent/               # Agent 2.0：planner / executor / model_router / safety / trust + plugins
├─ addons/super_pack/         # 混合引擎与记忆库扩展
├─ legacy_v29/                # 旧版 v2.9 宿主（兜底本地大脑、旧界面、语音包）
├─ assets/                    # 图标、PE 版本信息
├─ docs/                      # 决策记录 ADR、测试矩阵、验收证据、快速开始（历史阶段文档）
├─ scripts/                   # build_exe / deploy_release / verify_release / register_task / selfcheck …
├─ tests/                     # pytest 回归集（含 v4.3 新测试）
├─ requirements.txt           # keyring / winotify / Pillow / pywebview / pystray / python-pptx / imap-tools
├─ requirements-dev.txt       # pytest / pyinstaller
└─ .gitignore
```

> 不入库：`.venv/`、`user_data/`（含 `puppy.db`、日志、账本）、`dist/`、`build/`、模型权重、语音/音频素材、AI 生成图片、`legacy_v29/生成/`、各类 `*.bak` 与本地配置备份。

## 安装与运行

### 方式一：直接使用发布包（推荐普通用户）

- 下载仓库 [Releases](https://github.com/oTATo666/polite-puppy-pet/releases/latest) 中的 Next 发布包（如本地已有 `PolitePuppyNext/` 目录，可直接运行 `PolitePuppyNext.exe`）。
- 系统需安装 **WebView2 Runtime**（Windows 11 自带；Windows 10 如缺失请装 Evergreen Runtime）。
- 本地模型为可选项：装好 [Ollama](https://ollama.com/) 并准备 `qianzhu-9b-stage2-v2:latest` 后自动启用；不装则以 `legacy_v29` 本地大脑运行。

### 方式二：从源码运行

前置：Windows 10/11、**Python 3.10**（64 位）、WebView2 Runtime。

```powershell
git clone https://github.com/oTATo666/polite-puppy-pet.git
cd polite-puppy-pet
py -3.10 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt

# 启动桌宠（双窗 GUI）
.venv\Scripts\python.exe -m app.main

# 常用自检
.venv\Scripts\python.exe -m app.main --version        # PolitePuppyNext 4.3.0
.venv\Scripts\python.exe -m app.main --check-config   # 校验/生成外置 user_data 与皮肤
.venv\Scripts\python.exe -m app.main --nightly --dry-run   # 日报干跑（不发信、不写正式状态）
.venv\Scripts\python.exe -m pytest -q tests/          # 运行回归测试
```

可选依赖与环境变量：

| 项目 | 说明 |
| :--- | :--- |
| Ollama 本地模型 | `http://127.0.0.1:11434`，默认模型 `qianzhu-9b-stage2-v2:latest`；可在设置页或 `user_data` 配置中修改 |
| `PUPPY_API_KEY` | 云端兜底（DeepSeek 兼容接口）的 API Key，仅从环境变量读取，不写入仓库或配置 |
| keyring | 邮件账号 / 授权码存 Windows 凭据管理器；缺失时自动降级为本地存档 |
| winotify | 桌面气泡通知；缺失时静默跳过 |
| F5-TTS 克隆音色 | 可选，本地服务；未启动时自动回退普通语音链路 |
| 数据目录 | 默认外置 `user_data/`（含 `config.json`、`puppy.db`、`logs/`、`ledgers/`、`reports/`、`skins/`）；可用 `--data-dir <路径>` 指定 |

### 方式三：自己打包（可选）

```powershell
# 仅检查构建环境，不真正打包
powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1 -CheckOnly
# 真正打包（PyInstaller onedir，产物在 dist\release，附 SHA256SUMS.txt 并自动自验）
.venv\Scripts\python.exe -m pip install pyinstaller
powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1
```

打包脚本会自动剥离 `user_data / songs / voices / models / .venv / __pycache__` 与 `*.wav / *.mp3 / *.onnx / *.pth / *.pt / *.safetensors` 等禁运内容。

## 隐私与安全

- **本地优先**：聊天记录、记忆库、账本、日志只写本机 `user_data/`；默认不联网；云端调用需显式配置 `PUPPY_API_KEY`。
- **收件人锁死**：日报只发给 keyring 登录账号本人，`config.json` 不接受自定义收件人字段。
- **冻结安全核**：`puppy_agent/core/safety.py` 受 SHA-256 门禁保护，修改即触发测试失败。
- **插件信任清单**：包内自带插件默认信任；用户自放插件默认禁用，文件被改动自动卸载。
- **越界需确认**：文件系统工具限制在沙盒根目录内，MEDIUM / HIGH 风险操作签发一次性确认令牌。
- 仓库不含 API Key、Token、邮箱授权码、私聊记录、用户 `user_data/`、语音样本与模型权重。

## 历史版本（v1.x）

v1.1 及更早版本是单文件 `main.py` 的轻量实现（透明立绘 + 本地大脑 + Agent 2.0 雏形 + 唱歌台），源码与说明见 [v1.1 标签](https://github.com/oTATo666/polite-puppy-pet/tree/v1.1)。Next 主线自 v4 起重构为 `app/` + `puppy_agent/` 模块化架构，两者不共享提交历史；v1.1 的 tag / release 保持原样。

## 相关

- 许可证：[MIT](LICENSE)
- 决策记录：[docs/DECISIONS.md](docs/DECISIONS.md)
- 测试矩阵：[docs/M4_TEST_MATRIX.md](docs/M4_TEST_MATRIX.md)
- Releases：<https://github.com/oTATo666/polite-puppy-pet/releases>
