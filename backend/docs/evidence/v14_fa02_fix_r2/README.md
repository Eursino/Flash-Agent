# FA-02 修复 R2 证据（MINOR-N1 / MINOR-N2）

## 基线与范围

- 任务：`t_0aa5cfae`
- 仓库：`backend/flash-agent-backend/.worktrees/v14-fa02`
- 分支：`v1.4/fa02-builder`
- 起点：`fd43f87`（R2 审查报告 `docs/code_review_report_fa02_r2.md`，approved=true）
- 仅修复 2 项新 MINOR；生产代码零改动，未重跑全量矩阵，未进入 INFO / FA-03 / FA-04 范围。

## MINOR-N1：证据 README 复跑入口

- 修复 commit：`d49f317`
- 修前命令：`.venv/bin/python scripts/probes/fa02_equivalence_probe.py --help`
- 修前结果：`n1_before.log`，`ModuleNotFoundError: No module named 'tests'`，exit=1。
- 修后入口（当前安全重放形态）：`FA02_OUT="${TMPDIR:-/tmp}/fa02_replay.json" .venv/bin/python -m pytest -o addopts="" -q scripts/probes/fa02_equivalence_probe.py`
- 修后结果：`n1_after.log`，1 passed，exit=0；输出数据归档于 `replay_after.json`。
- 易变量口径：`config_snapshot_id` / `profile.sha256` / 计时字段为每次运行易变量，比较以 `fa02_compare_equivalence.py` 的排除口径为准；重放产物应写库外，勿改写已归档 `replay_after.json`。

## MINOR-N2：含 conversation 时 legacy 字段逐键相等

- 修复 commit：`3b1a296`
- 新增测试：`test_channel_run_result_with_conversation_preserves_legacy_fields`
- 断言：含 conversation 时键集合仅增量 `conversation`，其余 14 个 legacy 键逐键等于无 metadata 基线。
- 绿证据：`n2_green.log`，1 passed，exit=0。
- 证伪：scratch detached worktree 在 `as_dict()` 的 conversation 分支将 `executed_tools` 加 1；`n2_mutation_red.log` 显示新断言以 `executed_tools: 2 != 1` 失败，exit=1。变异 diff 见 `n2_mutation.diff`；验证后已还原并删除 scratch worktree。

## 定向回归

- `builder_fa01.log` / `builder_fa01.xml`：构建器 + FA-01 + FA-02 R1 回归（含本卡新增 1 项）**45 passed / 0 failed / 0 errors**。
- `channel_run_result_related.log` / `channel_run_result_related.xml`：`ChannelRunResult` 相关四个测试文件 **31 passed / 0 failed / 0 errors**。
- 未重跑 R2 已核验的全量矩阵（2779 tests / 0 failures / 0 errors / 8 skipped）。

## 凭据与范围

- `credential_scan_r2.json`：使用 `secret/pg.env` 的 3 个真实 PASSWORD 值，扫描本卡新增/改动文件，结果 **PASS / 0 命中**；扫描器只输出路径与变量名，不打印值。
- 本卡改动仅 R1 证据 README、FA-02 回归测试、R2 证据目录与工程日志；`runtime/` 零改动。
