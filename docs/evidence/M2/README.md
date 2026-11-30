# M2 方向 A · 真包验收原始账本（归档）

> 目的：消除对 `E:\tmp\ppn_m2\ledgers\` 的依赖（临时目录随时可能被清理），保证"3/3 出结论"有逐包原始证据。

| 账本 | 被验包 | 结论 | 级别 |
|---|---|---|---|
| `..\T0-T3\verify_ledger.json` | `Promise_v1.5_PR-P5-13a_完整交付与验收包.zip`（62,642,429 B） | **trusted 可信** | 6（L1 6/6 · L2 10/10 · L3 31/31 · L4 126/126 · L5 `e2ad9568`） |
| `verify_result_1.json` | `polite_puppy_v29_p6_dev_src.zip`（13,550,588 B） | undetermined | 0（无 SHA256SUMS / 无 evidence） |
| `verify_result_2.json` | `promise-hybrid-lite_測試包_用完可刪.zip`（192,935 B） | undetermined | 0（无 SHA256SUMS / 无 evidence） |
| `verify_result_3.json` | `polite_puppy_v29_p5.zip`（121,978,159 B） | undetermined | 1（L1 4/5，差异 `礼貌小狗_v2.9.lnk`） |

复跑（任选一包）：

```powershell
cd E:\ppn_workspace\repo
.venv\Scripts\python.exe -m app.main --verify "<包路径>"
```

说明：`undetermined` 不是失败，是"无证据可判"的正确结论——四档结论的语义即"证据不足时绝不判 trusted"。
