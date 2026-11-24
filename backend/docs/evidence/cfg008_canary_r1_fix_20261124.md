# CFG-008 灰度设计纠正（B-1 + M1~M5）修复证据

- 修复卡：`t_0e7e20d6`（被审提交 `55ac153` / `c23c3e0`，审查报告
  `docs/code_review_report_canary_r1.md`，approved=false，28 探针）
- 基线：`main@f39a4a3`（本卡先把灰度提交合流到 main：`0007_confirmations` /
  `0008_runtime_tags` 已占用编号，灰度迁移重编号为 `0009_canary_batches`）
- 分支：`t_0e7e20d6`（本地两提交：`d71b032` 合流 + `389e131` 修复，未 push）
- 运行方式：隔离 worktree `/opt/data/projects/flash-agent/.worktrees/t_0e7e20d6`，
  `PYTHONPATH=$PWD <主仓>/.venv/bin/python -m pytest -o addopts=""`（worktree 无 .venv）

## 1. 逐项 → 实现 → 证据

| 项 | 实现（文件:函数） | 效果级证据（真实链路） |
|---|---|---|
| **B-1** 发布不再扇出全机队、只下发试点批次 | `console/services/config_service.py:hold_desired`（desired 退回 applied，未应用则置空）+ `canary_service.create_canary`（对全部非试点成员调用）+ `console/control/plane.py:_collect_config_pushes` 灰度批次门控（`canary_service.dispatch_confinement`） | `test_publish_then_canary_confines_blast_radius_to_pilot`：真实 `POST /config-versions/{id}/publish` 后 desired=目标版本×4 → `POST /runtime-groups/{id}/canary` 后 desired=旧版本×3 + 真实 `_collect_config_pushes` 下发面 **= {试点}**（修复前 = 4 台） |
| **B-1 加固** 中途再发布/再 apply 不放宽下发面 | `plane._canary_confined`：活跃灰度编排中的版本只对「试点 + 已结算批次」下发 | `test_publish_during_canary_cannot_widen_dispatch_surface`：灰度 pending 期对未确认成员 `POST /runtimes/{id}/config:apply`（desired 被写成目标版本）→ 下发面仍只有试点 |
| **M1** 扩大阶段每批同样健康检查 | `canary_service._intercept_unhealthy`（advance 扩大分支入口，试点 + 每个已确认批次成员逐台 `_health_observation`） | `test_pilot_degraded_midway_stops_next_batch`：试点在批 1 后转 degraded → `stopped / PILOT_DEGRADED_MIDWAY`，后续成员 desired 仍为旧版本、下发面与之不相交（修复前会继续外扩 4 台） |
| **M2** 注销/丢失成员不得静默吸收 | `_expand_next_batch` / `_settle_open_batch`：revoked/丢失 → `failure(status=unavailable)` + `stopped / MEMBER_UNAVAILABLE:<id>`；`_finalize` 仅在 `applied_count == member_count` 时 succeeded；`progress` 增 `not_applied_count / skipped_count / failed_count / complete` | `test_revoked_member_is_not_silently_absorbed`：2/3 已应用、第 3 台注销 → `stopped`（非 succeeded）+ `failed_count=1` + `complete=false` + 本批 `dispatched_runtime_ids=[]`（修复前：`succeeded` + percent 66.7） |
| **M3** 创建幂等 / 同组活跃唯一 / advance 幂等 | 迁移 `0009` 增 `idempotency_key` + 部分唯一索引 `(created_by, idempotency_key) WHERE <> ''`；`create_canary` 同键重放返回原灰度、换目标 409；同组活跃灰度 409；`advance` 用流水里的 `advance_key` 去重 + 「上一批未全部 applied 不放下一批」 | `test_canary_create_idempotency_and_active_uniqueness`（201→200 同 id、库里仅 1 条、409 `CANARY_ALREADY_ACTIVE`、409 `IDEMPOTENCY_KEY_CONFLICT`）；`test_success_path...`：同 key 重放不重复扩批、未应用完再推进批次流水不变 |
| **M4** 应用超时判定 + 可取消 | `Settings.canary_apply_timeout_seconds`（默认 1800s）+ `_settle_open_batch` 观察窗口（超时 → `stopped / MEMBER_APPLY_TIMEOUT:<id>` + `failure(status=apply_timeout)`）；新增 `POST /api/v1/canary/{id}/abort` → `stopped / ABORTED` + `config.canary.abort` 审计 | `test_apply_timeout_fails_batch_instead_of_expanding_forever`（把批次下发时间拨回 1h → 判失败，再推进仍 stopped，不再永驻 expanding）；`test_abort_ends_expanding_canary_with_audit`（abort 200/stopped/ABORTED + 1 条审计；重复 abort 409） |
| **M5** 效果测试禁用 `clear_desired()` | 重写 `tests/test_cfg008_canary_rollout.py`：发布/灰度/推进全走 HTTP 产品链路，设备回执走真实 `handlers._handle_config_applied`，下发面断言用真实 `ControlPlane._collect_config_pushes`；删除 `clear_desired()` 及其全部调用点 | 测试文件内无 `clear_desired`（`grep` 0 命中）；B-1 用例的起点是「发布已把 desired 扇到 4 台」的真实状态 |

附加（合流后才会暴露/顺带修）：

- **MINOR-1**（security_issues=1）健康门禁 fail-closed：设备未上报
  `effective_config_sha256` 不再默认放行（`reason=sha_unreported`）。
- **MINOR-2** 试点记录丢失：结果写显式非成员键 `__pilot__`，payload 扫非成员键，
  失败不再「有记录但看不到」。
- **MINOR-8** 迁移重编号 0009（`down_revision=0008_runtime_tags`，`user_version=9`，表数不变）。
- **MINOR-9** 契约重导出（仓库内副本 + 项目级 `docs/contracts/openapi.json`，新增 abort path）。
- **INFO-1** `batch_size: true` 不再被接受为 1（`CanaryCreate` 拒绝布尔）。
- **SEC-005** `_audit_batch` / `_audit_canary` 补 `before` / `after`（main 上的静态扫描门禁）。

**未做（如实声明，不在本卡 B-1+M1~M5 范围）**：MINOR-3（可重试停止后重推会回改批次 0 的
`status/finished_at`，仍是「追加+回改该批终态」）、MINOR-4（脏 `batches_json` 静默返回空流水，
无 `batch_parse_error` 审计）、MINOR-5（版本 `apply_status=failed` 与设备不健康共用
`PILOT_UNHEALTHY`）、MINOR-6（跨模板版本 `config_diff={}` 且 sha 假相等）、MINOR-7
（成员是创建时快照，payload 无 `group_member_count` 对照）。

## 2. 定向回归（真实链路）

```
tests/test_groups_canary.py tests/test_cfg008_canary_rollout.py        20 passed
tests/test_sec005_audit_before_after.py + 上面两文件                     24 passed
tests/test_db_schema.py tests/test_console_api.py tests/test_openapi_contract_sync.py
    （契约重导出前）2 failed（仅 openapi paths 漂移）→ 重导出后 28 passed
```

## 3. 全量 pytest（重定向只读 tail）

修复树（`.worktrees/t_0e7e20d6`，基于 main@f39a4a3 + 本卡两提交）：

```
16 failed, 913 passed, 1 skipped, 1 warning in 525.32s (0:08:45)
```

干净基线 `f39a4a3`（隔离 worktree `cache/scratch/wt-canary-base`，同一解释器/同一命令）：

```
16 failed, 895 passed, 2 skipped, 1 warning in 465.57s (0:07:45)
```

**失败集合逐字相同**（`diff` 空；16 条全部是 runtime 侧既有失败，与本卡无关）：

```
FAILED tests/test_bug_r3_001_provider_failure.py::test_legacy_duplicate_user_turn_is_merged_on_retry
FAILED tests/test_fr012_no_duplicate_write.py::test_successful_write_replays_without_second_business_write
FAILED tests/test_fr012_no_duplicate_write.py::test_timeout_marks_unknown_and_never_writes_twice
FAILED tests/test_fr012_no_duplicate_write.py::test_cancel_marks_unknown_and_never_writes_twice
FAILED tests/test_fr012_no_duplicate_write.py::test_crash_mid_write_does_not_duplicate_on_restart
FAILED tests/test_fr013_dry_run_compare.py::test_dry_run_mocks_writes_and_really_executes_reads
FAILED tests/test_fr013_dry_run_compare.py::test_dry_run_is_not_an_approval_suspension
FAILED tests/test_fr013_dry_run_compare.py::test_compare_executes_both_engines_or_degrades_honestly
FAILED tests/test_fr013_dry_run_compare.py::test_compare_rejects_unknown_engine_at_api_boundary
FAILED tests/test_m08_m11_contract.py::test_operations_list_and_audit_dto
FAILED tests/test_rt001_startup_schema.py::test_startup_refuses_to_serve_when_critical_fields_missing[*]（4 条）
FAILED tests/test_rt001_startup_schema.py::test_applied_invalid_falls_back_to_last_good
FAILED tests/test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime
```

净增 18 条通过用例（913 vs 895）即本卡新增/重写的灰度效果断言。

## 4. 迁移链与表数

```
0001 → 0002 → 0003 → 0004 → 0005 → 0006 → 0007_confirmations
     → 0008_runtime_tags → 0009_canary_batches      PRAGMA user_version = 9
```

`0009` 只 `ADD COLUMN`（`batch_size` / `batches_json` / `idempotency_key`）+ 一条部分唯一
索引，表数不变（30 张）；存量行回填 `1 / [] / ''`，不伪造历史批次与幂等键
（`tests/test_db_schema.py::test_migration_0009_adds_canary_batches` 覆盖回填、索引与
「空键不冲突 / 非空键重复冲突」）。
