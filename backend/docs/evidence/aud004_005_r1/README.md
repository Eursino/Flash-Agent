# AUD-004/005 审查 R1 修复 —— 测试证据（2026-11-24）

被修卡：`t_42fc7ddb` ｜ 审查报告：`docs/code_review_report_aud004_005_r1.md`
修复日志：`docs/fix_log_backend_aud004_005_review_r1_20261124.md`

## 1. 全量口径（两棵树同一解释器、同一命令）

解释器：`backend/flash-agent-backend/.venv/bin/python`（Python 3.13.5 / pytest 9.2.0）
命令（在各自 worktree 内）：

```bash
cd <worktree> && PYTHONPATH=$PWD <venv>/python -m pytest \
    --junitxml=<out>.xml -p no:cacheprovider
```

| 树 | 内容 | 结果 | 产物 |
|---|---|---|---|
| 干净基线（`git worktree add --detach … 21bf326`） | main tip，**不含**本卡任何改动 | **16 failed, 882 passed, 2 skipped**（900 collected，709.71s） | `full_suite_baseline_21bf326.xml` |
| 本卡分支 `t_42fc7ddb` | 21bf326 + 本卡修复（含 §5 的 main 断链止血） | 见 §3 | `full_suite_after_fix.xml` |

## 2. 干净基线的 16 条失败（**均为 main 既有红，与本卡无关**）

```
tests/test_rt001_startup_schema.py::test_startup_refuses_to_serve_when_critical_fields_missing[missing provider.base_url-…]
tests/test_rt001_startup_schema.py::test_startup_refuses_to_serve_when_critical_fields_missing[missing runner section-…]
tests/test_rt001_startup_schema.py::test_startup_refuses_to_serve_when_critical_fields_missing[non-integer max_model_calls-…]
tests/test_rt001_startup_schema.py::test_startup_refuses_to_serve_when_critical_fields_missing[missing schema_version-…]
tests/test_rt001_startup_schema.py::test_applied_invalid_falls_back_to_last_good
tests/test_fr012_no_duplicate_write.py::test_successful_write_replays_without_second_business_write
tests/test_fr012_no_duplicate_write.py::test_timeout_marks_unknown_and_never_writes_twice
tests/test_fr012_no_duplicate_write.py::test_cancel_marks_unknown_and_never_writes_twice
tests/test_fr012_no_duplicate_write.py::test_crash_mid_write_does_not_duplicate_on_restart
tests/test_fr013_dry_run_compare.py::test_dry_run_mocks_writes_and_really_executes_reads
tests/test_fr013_dry_run_compare.py::test_dry_run_is_not_an_approval_suspension
tests/test_fr013_dry_run_compare.py::test_compare_executes_both_engines_or_degrades_honestly
tests/test_fr013_dry_run_compare.py::test_compare_rejects_unknown_engine_at_api_boundary
tests/test_m08_m11_contract.py::test_operations_list_and_audit_dto
tests/test_bug_r3_001_provider_failure.py::test_legacy_duplicate_user_turn_is_merged_on_retry
tests/test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime
```

根因（逐条对齐 traceback，见基线 junit / 本目录日志）：

1. **RT-001 回归（13 条）**：`runner.mode: 'flash' 不在 ['direct','fast_tool','complex']` →
   `STARTUP_SCHEMA_INVALID` → `/v1/execute` 全 503。来自 `8e522e0`（RT-001 启动 Schema 校验）
   与既有 `runner_mode="flash"` 默认值冲突，**不是本卡范围**；fr012/fr013/m08_m11/bug_r3_001
   的失败都是同一条 503 的下游表现。
2. **`channel.enabled` 断链（1 条）**：`8e522e0` 在 `resources.py` 审计 before 里写了不存在的
   `channel.enabled` → `/channels/{id}/connect|test|send` 500。本卡以**独立 commit**止血
   （`fix(console): 修复 main 上 channel.enabled 断链`），修复后该用例绿。
3. `test_orm_metadata_matches_migrated_schema` 在干净基线是**绿**的（只在被我中途改文件的
   一次运行里红过）；本卡新增迁移 `0009` 后仍绿（列集合与 ORM 同步更新）。

## 3. 本卡分支的结果

见 `full_suite_after_fix.xml` / `full_suite_after_fix_tail.txt`：

| 运行 | 结果 | 说明 |
|---|---|---|
| 本卡分支全量（`full_suite_after_fix.xml`） | **16 failed, 886 passed, 2 skipped**（727.99s） | 其中 15 条是基线继承的 RT-001 回归下游红；1 条是**本卡新增迁移**把 `user_version` 8→9 后 `test_console_api.py::test_ready_reports_wal_and_schema` 的硬编码断言未同步（自造，已在同一提交内修好） |
| 修好该断言后的定向复跑（`targeted_after_fix.log`） | **90 passed**（含 `test_console_api.py` 全量、`test_db_schema.py`、`test_wecom_*`、AUD-004/005 两文件） | 见 §4 命令 |

结论（可复核）：
- 失败集合 = 干净基线 16 条 **减去**本卡止血的
  `test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime`
  = 15 条，全部是 RT-001 回归的下游红（`runner.mode='flash'` 与启动 Schema 冲突）。
- **本卡未引入任何遗留新失败**：`after − baseline` 为空（唯一一次自造红已在本卡内修掉）。
- 本卡新增用例（5 条）+ 改口径用例（2 条）+ 迁移同步用例（`test_db_schema.py`、
  `test_console_api.py`）全绿，见 `targeted_after_fix.log`。

## 4. 定向复跑（本卡修复面）

```bash
cd <worktree> && PYTHONPATH=$PWD <venv>/python -m pytest \
  tests/test_aud004_005_review_r1_fixes.py \
  tests/test_audit_aud004_005.py tests/test_db_schema.py \
  tests/test_wecom_channel.py tests/test_wecom_runtime_wiring.py \
  tests/test_console_api.py -p no:cacheprovider
```

产物：`targeted_after_fix.log`。
