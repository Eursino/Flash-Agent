# 修复日志：v1.1 R6-BE-fix（MAJOR-1 profile 目标口径 + 6 MINOR）

- 卡：kanban `t_ce76887c`｜审查依据：`docs/code_review_report_v11_r6_be_r1.md` §3.1 / §3.2 / §5
- 分支：`v1.1/r6-be-r2`，基 `v1.1/r6-be` @ `7d4ce21`（未 push、未改 main）
- 证据：`docs/evidence/v11_r6_be_fix/`（基线红/修复绿、变异、全量矩阵、契约与凭据核查）
- 工程日志：`docs/project_engineering_log.md`（同日条目）

## 1. MAJOR-1 目标版本的 `profile` 被「当前层」覆盖/剔除（回归）

| 项 | 内容 |
|---|---|
| 位置 | `console/services/config_service.py::effective_config_for_version`（旧 1782-1802） |
| 根因 | `body` 是**目标版本**解析结果，却把**当前** `runtime_layers(...)` 传给 `apply_runtime_sections`；`_highest_layer_profile(当前层)` 于是用 v1 的 profile 覆盖 v2 的 profile（v2 无 profile 时直接 `pop`）→ 「若应用它」不再等于应用后的真实内容。同模板 v1→v2、Runtime 钉 v1 时，v2 新增/修改/删除 profile 一律 DryRun「配置无变化」，`target_sha256` 失真（P1-1 要消灭的「同一配置两套 sha256」在 profile 维度复现） |
| 修复① | 新增 `target_layers_for_version()`：目标层集的**唯一**解析点，返回 `(target_layers, resolved_body)`；`config_for_version` 与 `effective_config_for_version` 共用同一次解析（同时解决 MINOR-6 的重复解析） |
| 修复② | `effective_config_for_version` 用**目标层集**调用 `apply_runtime_sections` —— 组织级段由目标版本的层决定 |
| 修复③ | `apply_runtime_sections` 改为返回**新字典**（`dict(body)` 浅拷贝）不再就地修改入参；`effective_config_detail` 接住返回值（否则 channels/profile 会被无声丢弃 —— 本卡自测当场抓到并修正） |
| 回归用例 | `test_dry_run_reports_profile_added/changed/removed_in_target_version`：三条都要求 DryRun 报 `profile.*`，且 `target_sha256 == 应用后设备上报哈希 == desired_manifest.sha256` |

数字（同一份用例，只换树）：基线 `7d4ce21` **3 failed**（三条 profile 用例全部「配置无变化」）
→ 修复树 **11 passed**；变异回「当前层」后 **4 failed**（三条 profile + 单次解析）。

## 2. 六条 MINOR 逐项

| 编号 | 位置 | 修复 | 守门用例 |
|---|---|---|---|
| M1 | `config_service.desired_manifest`；`routes/config_m2.py` `GET /config:diff`；`canary_service._diff_record` | 分类基线一律 `applied_effective_body`（设备回报优先，无回报用「已应用版本 + 当前组织级段」重建）。存量未回报 `applied_config_json` 时不再出现 `channels` 伪差异；fix log §1.3 的口径声明至此与实际改动范围一致 | `test_manifest_and_diff_use_effective_baseline_without_applied_json` |
| M2 | `config_service.mode_ceiling_issues` | 校验字段补 `max_recovery_calls`（`MODE_LIMITS` 本就带该上限）；fast_tool 8 → `valid=false` / publish 409，与运行期 `clamp()` 同源 | `test_validate_rejects_max_recovery_calls_above_ceiling` |
| M3 | `config_m2.apply_config` / `rollback_config`；新增 `scripts/clamp_version_budgets.py`；`schemas.Config{Apply,Rollback}Out.warnings` | 存量已发布越界版本仍可应用（**不回溯存量**：已发布 body 是不可变快照，改写会改变设备侧已应用哈希），但 apply/rollback 返回 `warnings`（`MODE_CEILING_EXCEEDED` + field/value/limit + `fix` 提示）并落审计 detail；一键纠正脚本在同模板下生成夹取后的 **draft** 版本（幂等、dry-run 默认） | `test_apply_and_rollback_warn_on_existing_out_of_bound_version`、`test_clamp_script_creates_draft_version_idempotently` |
| M4 | `shared/protocols/enrollment.py`、`routes/fleet.py` | 新增 `runtime_container_name()` 作为容器名唯一派生；`node_deployment_command(runtime_id=...)` 已知 Runtime 时产出 `fa-runtime-<id8>`（与 Runtime 命令 `--name` 逐字一致），Node 的 `_node_runtime_id()` 取该 Node 上最早登记的 Runtime；未知时才回落 `deployment_runtime_container` 配置默认值 | `test_node_command_container_matches_runtime_name` |
| M5 | `canary_service._health_observation` / `_verify_pilot` | 新增 `_org_section_change()`：设备上报哈希 == 其**应用时快照**（`applied_config_json`）且与目标配置的差异仅限 `profile`/`channels` → `reason=org_section_changed`、stop 原因 `PILOT_ORG_SECTION_CHANGED`（可重试），错误里带真实变化路径；设备跑偏/陌生哈希仍是 `sha_mismatch + PILOT_UNHEALTHY` | `test_canary_org_channel_change_is_not_reported_as_sha_mismatch` |
| M6 | `config_service` | 层集单次解析（`target_layers_for_version`）；`apply_runtime_sections` 不再就地修改入参 | `test_effective_config_for_version_resolves_layers_once`、`test_apply_runtime_sections_does_not_mutate_input_body` |

## 3. 数字

- 定向：`tests/test_r6_be_fix_profile_and_minors.py` **11 passed**；
  同族回归（r6-be P1/P2/P3 + canary + config center + channels + dryrun + profile + sec005）
  **124 collected / 123 passed / 1 skipped / 0 failed**（96.90s；skip 为无 `pg_dump` 桩的环境产物）。
- 全量 PG 矩阵（真实 PG 16，`-m "not sqlite_only"`）：**1465 collected / 1457 passed /
  8 skipped / 0 failed / 0 errors，920.31s**（8 skip 全为环境产物：备份链路无 `pg_dump` 桩、
  worktree 外契约副本路径、平台符号位；与审查者 1454 collected 的差异 = 本卡新增 11 条用例）。
- 契约：`docs/contracts/openapi.json` 双副本重导（108 paths），`test_openapi_contract_sync` 绿。
- 凭据：本卡改动面 + 证据 16 文件 / 512,556 bytes、`secret/pg.env` 3 个真实口令值 →
  **0 命中**；带口令 DSN **0 处**。全仓 `docs/`（1,754 文件 / 57 MB）口令值亦 **0 命中**。

## 4. 风险与后续

- 新增 stop 原因 `PILOT_ORG_SECTION_CHANGED`（已加入 `RETRYABLE_STOP_REASONS`）：前端若按
  枚举渲染 stop 原因需同步文案（后端不阻塞，字段仍是字符串）。
- `ConfigApplyOut` / `ConfigRollbackOut` 新增 `warnings`（默认 `[]`，向后兼容）；前端可选择性展示。
- 一键纠正只生成 **draft** 版本：发布前仍要过 validate/publish 双门（越界值已被夹取，必过）。
  存量已应用越界版本不会自动改写 —— 需要运维显式发布并下发纠正版本。
- `_diff_record` 的 applied 侧同时切到生效口径（与 M1 同根），灰度失败差异里不再出现伪 `channels` 差异。
