# R6-BE-fix 证据包（MAJOR-1 profile 目标口径 + 6 MINOR）

- 卡：kanban `t_ce76887c`｜前序审查：`docs/code_review_report_v11_r6_be_r1.md` §3.1/§3.2/§5
- 分支：`v1.1/r6-be-r2`（基 `v1.1/r6-be` @ `7d4ce21`；未 push、未改 main）
- 环境：隔离 worktree `/opt/data/profiles/backend_dev/cache/scratch/r6be-r2`
  + 基线对照 worktree `scratch/r6fix-base`（`7d4ce21` 只额外拷入本卡用例）
  + 真实 PostgreSQL 16（凭据经 `secret/pg.env` 环境变量注入，日志/文档零回显）

## 1. MAJOR-1 回归 → 修复（同一份用例，基线红 / 修复绿）

用例：`tests/test_r6_be_fix_profile_and_minors.py`（11 条）中的三条 profile 回归 +
单次解析守门；同一文件原样拷进基线树运行，**只换树不换断言**。

| 场景（同模板 v1→v2，Runtime 钉 v1） | 基线 `7d4ce21` | 修复 `v1.1/r6-be-r2` |
|---|---|---|
| v2 **新增** profile | DryRun `hot_reload / []`「配置无变化」 | `changed_paths` = 6 个 `profile.*`；`target_sha256` == 应用后设备上报哈希 |
| v2 **修改** profile A→B | 同上（`target_profile` 仍是 v1 的 A） | `profile.assembled_sha256/profile_slug/profile_name` 变化 |
| v2 **删除** profile | 同上（目标 body 仍有 v1 的 profile） | 6 个 `profile.*` 变化、目标 body 无 `profile` |
| `runtime_layers` 解析次数 | 2 次（`config_for_version` + 重复解析） | **1 次**（`target_layers_for_version` 单点） |

原始输出：`red_on_before.log`（基线，3 failed）、`green_on_after.log`（修复，11 passed）、
`mutation.log`（改回「当前层」变异 → 3 条 profile 用例 + 单次解析用例全红）。

## 2. 6 条 MINOR 的定向取证

| MINOR | 守门用例（同文件） | 结论 |
|---|---|---|
| 1 `applied_effective_body` | `test_manifest_and_diff_use_effective_baseline_without_applied_json` | 存量无 `applied_config_json`：`change_class=hot_reload`、`changed_paths=[]`、`config:diff.changes={}`（旧码为 `component_restart/["channels"]`） |
| 2 `max_recovery_calls` | `test_validate_rejects_max_recovery_calls_above_ceiling` | fast_tool `max_recovery_calls=8` → validate `valid=false`（`MODE_CEILING_EXCEEDED`），publish 409 |
| 3 存量越界 | `test_apply_and_rollback_warn_on_existing_out_of_bound_version`、`test_clamp_script_creates_draft_version_idempotently` | apply 202 + 三条 warnings（含 `fix` 提示）；rollback 同样告警；`scripts/clamp_version_budgets.py` 生成夹取后的 draft 且幂等 |
| 4 Node 容器名 | `test_node_command_container_matches_runtime_name` | Node 命令 `FA_NODE_RUNTIME_CONTAINER=fa-runtime-<id8>` == Runtime 命令 `--name`；未知 `runtime_id` 才回落配置默认值 |
| 5 `org_section_changed` | `test_canary_org_channel_change_is_not_reported_as_sha_mismatch` | 灰度期间新增通道 → `stopped / PILOT_ORG_SECTION_CHANGED`，check `reason=org_section_changed` 并给出 `channels` 变化路径；设备报陌生哈希仍 `PILOT_UNHEALTHY/sha_mismatch` |
| 6 单次解析 + 无副作用 | `test_effective_config_for_version_resolves_layers_once`、`test_apply_runtime_sections_does_not_mutate_input_body` | 层集只解析 1 次；`apply_runtime_sections` 返回新字典、入参原样 |

## 3. 全量 PG 矩阵

见 `full_matrix.log` / `junit_full.xml`（`-m "not sqlite_only"`，真实 PG 16）：

```
1465 collected / 1457 passed / 8 skipped / 0 failed / 0 errors, 920.31s
```

8 个 skip 全为环境产物（无 `pg_dump`/`pg_restore` 桩的备份链路、worktree 外契约副本路径、
平台符号位）。逐族定向（r6-be P1/P2/P3、canary、config center、channels、dryrun、profile、
sec005）见 `targeted_suites.log`：**124 collected / 123 passed / 1 skipped**（96.90s）。

## 4. 契约 / 审计 / 凭据

- `docs/contracts/openapi.json`（仓库副本）与项目级 `/opt/data/projects/flash-agent/docs/contracts/openapi.json`
  均由 `scripts/export_openapi.py` 重新导出（108 paths），包含新增
  `ConfigApplyOut.warnings` / `ConfigRollbackOut.warnings`。
- `test_openapi_contract_sync.py` 全绿（worktree 外副本 skip 由 §4 手工比对覆盖）。
- `test_sec005_audit_before_after.py` 全绿：新审计点（`config.version.clamp_budgets`）显式 `before=/after=`。
- 凭据：日志/文档/证据中 `secret/pg.env` 口令值 **0 命中**、带口令 DSN **0 命中**。
