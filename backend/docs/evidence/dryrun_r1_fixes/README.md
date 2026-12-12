# 证据：DryRun/Compare 审查 R1（BLOCKER-1 + 3 MAJOR）修复（t_0a2250d0 / 收尾 t_25db04e5）

- 审查报告：`docs/code_review_report_dryrun_r1.md`
- 修复说明：`docs/fix_log_backend_dryrun_b1_3major_20261124.md`
- 隔离 worktree：`backend/.worktrees/t_0a2250d0`（分支 `t_0a2250d0`，基于 `f39a4a3`，未 push）
- 解释器：主仓 `.venv/bin/python` + `PYTHONPATH=<worktree>`（worktree 内无 `.venv`）
- 命令统一带 `-o addopts=""`（项目 addopts 自带 `-q`，再叠 `-q` 会压掉计数行）

## 文件

| 文件 | 内容 | 关键结果 |
|---|---|---|
| `t25db_targeted.log` | 接力首轮目标套件（B1/M1-M3 新用例 + FR-012 + FR-013 两文件） | 26 passed |
| `t25db_full.log` | 接力首轮全量（代码复核前） | 13 failed / 907 passed —— 5 条本卡回归 + 8 条基线既有 |
| `t25db_base_subset.log` | **基线 `f39a4a3` 干净 worktree**（`wt-t25db-base`）跑同一批 13 条失败用例 | 8 failed / 13 passed —— 证明这 8 条改动前就失败 |
| `t25db_rerun5.log` | 修 `known_tools` 后复跑 5 条回归 | 4 passed / 1 failed（`test_effect_ledger_survives_restart` 键参数写错 → 已改） |
| `t25db_targeted2.log` | 终态目标套件（effects/review_fixes/approval/fr012/fr013×2/b1_major/runtime_runner） | 90 passed |
| `t25db_full2.log` | **终态全量**（权威） | **912 passed / 8 failed / 2 skipped**（533.78s） |
| `failure_set_compare.txt` | 终态失败集 vs 基线失败集 | 逐行 diff 为空（**IDENTICAL**） |

## 归因

终态 8 条失败全部在基线 `f39a4a3` 上同样失败（同一批用例、同一断言），与本卡改动无关：

- `test_bug_r3_001_provider_failure.py::test_legacy_duplicate_user_turn_is_merged_on_retry`（启动期配置校验 503）
- `test_m08_m11_contract.py::test_operations_list_and_audit_dto`（Console 契约 DTO 漂移）
- `test_rt001_startup_schema.py::*` ×5（`caplog` 未捕获启动校验日志）
- `test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime`（`Channel` 无 `enabled`）

本卡修复的 5 条回归（首轮全量出现、终态消失）：内置工具被 MCP executor 抢路由、多批次夹具被意图去重
合并、native 闸门误伤纯文本任务、两处旧账本键断言。逐条说明见修复说明 §5。

## 复现

```bash
cd /opt/data/projects/flash-agent/backend/.worktrees/t_0a2250d0
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts="" -q -p no:cacheprovider
```

基线对照（干净树，同一条用例集合）：

```bash
cd /opt/data/profiles/backend_dev/cache/scratch/wt-t25db-base   # git worktree add <path> f39a4a3
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts="" -q -p no:cacheprovider <同一批 testid>
```
