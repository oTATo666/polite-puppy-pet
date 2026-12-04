# 礼貌小狗 Next · 统一图标资产（AG-6c）

本目录保存由 v2.9 原版图标资产派生的五处统一图标（EXE 资源 / 窗口 B 标题栏与任务栏 / 系统托盘双态 / 桌面 `.lnk` 捷径 / 打包随附只读资产）。

## 1. 原始来源与交叉校验
- **主来源（优先级 1：源码原 `.ico`）**：
  - 归档路径：`E:\polite_puppy_v29_p5\polite_puppy_v29_p5_dev_src.zip`
  - 内部条目：`polite_puppy_v29_p5_dev_src/01_程序/dog_girl.ico`
  - 文件大小：`199,003 B`
  - SHA-256：`e15ed472250e50dea91f684ec0014b56e23ef747270accf653bf985d65c8105b`
- **原版 EXE PE 交叉核验**：
  - 目标文件：`E:\polite_puppy_v29_p5\PolitePuppy\PolitePuppy.exe`
  - `RT_GROUP_ICON`（ID=1）最高层 256×256 PNG SHA-256：`240c09a212ab08e439bb9c03a7e4bcc1afc2a96774461dc70d16ba2463d5e633`
  - 与 `dog_girl.ico` 的 64×64 缩略图 RGBA 平均像素差：`[0.0, 0.0, 0.0, 0.0]`（逐像素一致）
- **提取与生成方式**：
  - 使用 Python `zipfile` + `Pillow`（零额外第三方提取工具，未改动 `E:\polite_puppy_v29_p5`）从 `dog_girl.ico` 读取 256×256 RGBA 主帧，补全 `24×24` 档位导出 7 档多分辨率 `polite_puppy.ico`，并以 `LANCZOS` 缩放导出 128×128 RGBA `tray_base.png`。

## 2. 产物清单与校验
| 文件 | 规格 | 大小 | SHA-256 | 与源图 64×64 RGBA 均差 |
|---|---|---:|---|---|
| `polite_puppy.ico` | 7 档：`16 / 24 / 32 / 48 / 64 / 128 / 256` px（RGBA） | 200,958 B | `cba76cab77b935a92a7c40cbe97b46a5aa6b0777ab6391bf639f581f468d2830` | `[0.0, 0.0, 0.0, 0.0]` |
| `tray_base.png` | `128 × 128` px（RGBA） | 39,454 B | `0ea723ff4a6f3074a62be65ca115e91ccf0cfa376f595e658d5bda4d3e667ecc` | `[2.34, 2.16, 2.31, 0.14]` |
