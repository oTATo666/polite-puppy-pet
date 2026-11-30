# M4 测试矩阵（54 个函数 · 60 个用例）

> 由 `python scripts/gen_m4_matrix.py` 从测试源码生成，**与代码同源**。
> 6 条为参数化展开（命名 5 个输入 + 非法日期 3 个输入），故 pytest 收集数为 60。

| 组 | # | 用例 | 验证点 |
|---|---|---|---|
| A · 版本命名解析 | 1 | `test_parse_recognises_versions` | 见测试断言 |
| A · 版本命名解析 | 2 | `test_pr_suffix_is_kept` | 见测试断言 |
| A · 版本命名解析 | 3 | `test_name_without_version_needs_confirm` | 见测试断言 |
| A · 版本命名解析 | 4 | `test_document_flagged` | 见测试断言 |
| A · 版本命名解析 | 5 | `test_path_is_reduced_to_basename` | 见测试断言 |
| A · 版本命名解析 | 6 | `test_newest_picks_highest_and_ignores_unknown` | 见测试断言 |
| A · 版本命名解析 | 7 | `test_rank_puts_unknown_last` | 见测试断言 |
| A · 版本命名解析 | 8 | `test_date_ranks_above_semver` | 见测试断言 |
| A · 版本命名解析 | 9 | `test_categories_detected` | 见测试断言 |
| A · 版本命名解析 | 10 | `test_date_suffix_is_not_absorbed_into_semver` | 见测试断言 |
| A · 版本命名解析 | 11 | `test_invalid_calendar_date_needs_confirmation` | 见测试断言 |
| A · 版本命名解析 | 12 | `test_invalid_date_suffix_after_semver_needs_confirmation` | 见测试断言 |
| A · 版本命名解析 | 13 | `test_valid_date_suffix_after_v_underscore_is_not_a_minor_version` | 见测试断言 |
| A · 版本命名解析 | 14 | `test_non_date_eight_digit_suffix_remains_semver` | 见测试断言 |
| A · 版本命名解析 | 15 | `test_newest_tie_break_is_deterministic` | 见测试断言 |
| B · 引用检查与事务归档 | 1 | `test_text_provider_finds_hardcoded_path` | 见测试断言 |
| B · 引用检查与事务归档 | 2 | `test_text_provider_skips_heavy_dirs` | 见测试断言 |
| B · 引用检查与事务归档 | 3 | `test_lnk_provider_blocks` | 见测试断言 |
| B · 引用检查与事务归档 | 4 | `test_process_provider_blocks` | 见测试断言 |
| B · 引用检查与事务归档 | 5 | `test_clean_target_is_not_blocked` | 见测试断言 |
| B · 引用检查与事务归档 | 6 | `test_provider_failure_is_fail_closed` | 见测试断言 |
| B · 引用检查与事务归档 | 7 | `test_stage_rejects_missing_source` | 见测试断言 |
| B · 引用检查与事务归档 | 8 | `test_stage_rejects_existing_target` | 见测试断言 |
| B · 引用检查与事务归档 | 9 | `test_stage_rejects_nested_pair` | 见测试断言 |
| B · 引用检查与事务归档 | 10 | `test_stage_rejects_nested_targets` | 见测试断言 |
| B · 引用检查与事务归档 | 11 | `test_stage_rejects_destination_inside_source` | 见测试断言 |
| B · 引用检查与事务归档 | 12 | `test_stage_rejects_symlinks` | 见测试断言 |
| B · 引用检查与事务归档 | 13 | `test_stage_rejects_duplicate_target` | 见测试断言 |
| B · 引用检查与事务归档 | 14 | `test_commit_moves_and_records` | 见测试断言 |
| B · 引用检查与事务归档 | 15 | `test_failure_midway_rolls_back_everything` | 第二个目标父级被普通文件占位 → 必须整批回滚，第一个已移动的文件要还原。 |
| B · 引用检查与事务归档 | 16 | `test_restore_after_commit_brings_back` | 见测试断言 |
| B · 引用检查与事务归档 | 17 | `test_cross_volume_blocked_by_default` | 见测试断言 |
| B · 引用检查与事务归档 | 18 | `test_restore_compensates_already_restored_entries` | 见测试断言 |
| B · 引用检查与事务归档 | 19 | `test_restore_missing_source_is_reported` | 见测试断言 |
| B · 引用检查与事务归档 | 20 | `test_restore_compensation_failure_is_reported` | 见测试断言 |
| B · 引用检查与事务归档 | 21 | `test_rollback_uses_reverse_commit_order` | 见测试断言 |
| B · 引用检查与事务归档 | 22 | `test_directory_move_roundtrip` | 见测试断言 |
| B · 引用检查与事务归档 | 23 | `test_plan_moves_builds_layout` | 见测试断言 |
| C · 候选判定与账本 | 1 | `test_empty_input_returns_empty` | 见测试断言 |
| C · 候选判定与账本 | 2 | `test_newest_trusted_becomes_current` | 见测试断言 |
| C · 候选判定与账本 | 3 | `test_older_trusted_over_30_days_is_archivable` | 见测试断言 |
| C · 候选判定与账本 | 4 | `test_too_recent_is_kept_with_reason` | 见测试断言 |
| C · 候选判定与账本 | 5 | `test_rollback_point_ignores_age` | 回退点看的是"上一个可信版本"，与天数无关——两天前的版也能当回退点。 |
| C · 候选判定与账本 | 6 | `test_referenced_is_blocked_even_if_old` | 见测试断言 |
| C · 候选判定与账本 | 7 | `test_untrusted_is_never_archivable` | 见测试断言 |
| C · 候选判定与账本 | 8 | `test_no_trusted_means_nothing_is_current` | 见测试断言 |
| C · 候选判定与账本 | 9 | `test_summarise_groups_by_role` | 见测试断言 |
| C · 候选判定与账本 | 10 | `test_tail2_keeps_only_last_two_segments` | 见测试断言 |
| C · 候选判定与账本 | 11 | `test_tree_hash_stable_and_sensitive` | 见测试断言 |
| C · 候选判定与账本 | 12 | `test_record_batch_writes_rows` | 见测试断言 |
| C · 候选判定与账本 | 13 | `test_mark_batch_advances_status` | 见测试断言 |
| C · 候选判定与账本 | 14 | `test_invalid_status_rejected` | 见测试断言 |
| C · 候选判定与账本 | 15 | `test_recent_batches_order` | 见测试断言 |
| C · 候选判定与账本 | 16 | `test_ledger_rejects_missing_table_gracefully` | 未初始化的库应明确报 sqlite3 错误，而不是静默成功。 |

## 分组统计

| 组 | 函数数 |
|---|---|
| A · 版本命名解析 | 15 |
| B · 引用检查与事务归档 | 23 |
| C · 候选判定与账本 | 16 |

## 与计划书的对应

- §6 版本抽取（v / V_x / p / PR / date / 类别词）：A 组
- §6 引用检查（脚本 / lnk / 进程，fail-closed）：B 组前半
- §6 同盘 rename 事务、失败整批回滚、100% 还原：B 组后半
- §6 归档判定四条件（现行版 / 回退点 / 可归档 / 保留）：C 组前半
- §8 账本落库与路径脱敏（只存末两级）：C 组后半

> **跨盘政策：一律拦截**（`CrossVolumeError`），代码中**没有**显式放行开关。
> 原因：跨盘只能「复制 + 删源」，无法原子化，失败会留半份数据；详见 `docs/DECISIONS.md` ADR-007。
