# v1.1.2 FIX-BUG002 工程日志：灰度终态计数固化（与 status 一致）

- 卡片：`t_10f69fa5`（[v1.1.2][FIX-BUG002] 灰度终态计数固化）
- 分支 / 提交：`v1.1.2/fix-bug002`（基线 backend main **d13db76**）
  - `7f1f4a0` 代码 + 证伪用例（`console/services/canary_service.py`、`tests/test_v112_fix_bug002_canary_counts.py`）
  - 证据包 + 本日志（`docs/evidence/v112_fix_bug002/`）
- 缺陷来源：`docs/test_report_v112_verify.md` **BUG-002**（P2，数据一致性）
- 未 push、未改 main、前端零改动、无迁移/路由/契约变更

## 1. 缺陷与根因

`GET /api/v1/canary/{id}`（`canary_service.canary_payload()`）**每次请求**都用
`_member_counts(db, canary, version)` 现算：拿 Runtime **当前** `applied_version_id`
与灰度目标版本比对。终态没有冻结计数，于是：

1. 单成员灰度完成（`ef2bb432`，v26）→ `status=succeeded, applied_count=1, complete=true`；
2. 运维把成员回滚到旧版本（正常动作）；
3. 再查同一灰度 → `status=succeeded` 但 `applied_count=0 / not_applied_count=1 /
   progress.complete=false / percent=0.0`，而 `results[成员].status=applied`、
   `batches[0].status=applied`。

`status` 与 `progress` 互相打脸；轮询 `progress.complete` 的集成方会误判。

## 2. 修复（`canary_service.py`）

1. 新增 `TERMINAL_CANARY_STATUSES = {succeeded, stopped, failed}`。
2. 新增 `_snapshot_counts(canary)`：终态计数**只读 append-only 的 `results_json`**
   （完成时刻的每台结论；`advance` 对 succeeded/failed 直接返回、`abort` 对终态 409，
   之后不会再改写），口径与非终态一致（`applied` / `skipped` / 失败态 / 其余=
   `not_applied`）。
3. `canary_payload()`：终态走 `_snapshot_counts`，非终态保持 `_member_counts` 实时口径。
4. `progress.complete`：终态下与 status 一致（`succeeded=true`；`stopped/failed` 是
   「已收口但未成功完成」→ `false`，与既有失败用例语义一致）；非终态公式不变。
5. `_settle_applied_results()`：**成功收口时**把「Runtime 实际已是目标版本、但
   `results_json` 还停在 `desired_set`」的成员补记为 `applied`（设备回执先于批次结算、
   或灰度前设备已应用目标版本都会走到这里），保证 succeeded 的快照
   `applied_count == member_count`，而不是 1/2 却报 succeeded。只补记**确实已应用**的
   成员，不伪造任何未应用成员的结论。

不改库表、不新增迁移、不改 API 形状（`progress` 仍是 `dict[str, Any]`，OpenAPI 无变化）。

## 3. 证伪用例（`tests/test_v112_fix_bug002_canary_counts.py`，5 例）

全部走真实产品链路（发布 → 建灰度 → 真实 `CONFIG_APPLIED` handler → advance）；
「回滚」也走 `POST /runtimes/{id}/config:apply` + 真实回执。

| 用例 | 断言（修复目标） |
|---|---|
| `test_succeeded_canary_counts_frozen_after_member_rollback` | succeeded 单成员回滚后：status/phase/results/batches 不变；`applied_count=1`、`not_applied_count=0`、`percent=100.0`、`complete=true`；终态再 advance 幂等不改计数 |
| `test_succeeded_multi_member_counts_frozen_after_rollback` | 多成员全量完成、回滚其中一台后仍 2/2、100%、complete=true |
| `test_stopped_canary_counts_frozen_after_member_rollback` | stopped（2 应用 / 1 注销）成员回滚后仍 `applied_count=2 / failed_count=1 / percent=66.7`，`complete=false` 与 status 一致 |
| `test_succeeded_snapshot_settles_member_applied_before_batch` | 成员在批次结算前已是目标版本时，成功收口把 results 补记 applied → 快照 2/2，回滚后仍 2/2 |
| `test_active_canary_counts_stay_live_before_terminal` | **非终态实时口径不回归**：pending 下成员回滚 → `applied_count` 立刻掉到 0/1、`complete=false`，advance 如实 `stopped/PILOT_NOT_APPLIED` |

结果：修复前 **4 failed / 1 passed**（第 5 例是非终态守护，基线本就该绿），修复后
**5 passed**（证据：`baseline.log`、`new_tests_green.log/.xml`）。

## 4. 变异（证明每条断言真的咬住修复点）

| 变异 | 改动 | 结果 |
|---|---|---|
| M1 | `if terminal:` → `if False:`（终态也实时回算） | **4 failed / 1 passed**（4 条终态用例全红） |
| M2 | 快照把 `applied` 读成 `desired_set`（读错状态源） | **4 failed / 1 passed** |
| M3 | 终态 `complete` 恒为 false（退回「与 status 不一致」） | **3 failed / 2 passed**（succeeded 三例红） |
| M4 | 非终态也走快照（冻结了活跃灰度） | **1 failed / 4 passed**（非终态实时用例红） |
| M5 | 去掉成功收口的结果补记 | **1 failed / 4 passed**（「快照不短斤少两」用例红） |

## 5. PG 矩阵

`FA_TEST_DB_DIALECT=postgres`（真实 PG16，每用例独立 schema）：

```
tests=1956  failures=1  errors=0  skipped=9  duration=1137.38s
```

唯一的 failed 是 **`tests/test_v12_w11_http_tool.py::test_acceptance_8_no_secret_leaks_into_result_or_logs`**，
**与本次改动无关、且在本卡基线 d13db76 上已存在**：

- 现象：全量套件里该用例 `log_records` 为空（`assert "sha256:" in ''`）；standalone 通过，
  整文件单独跑 57 passed；
- 根因：`console/migrations/env.py` 的 alembic `fileConfig` 默认 `disable_existing_loggers=True`，
  任何先跑过 alembic upgrade 的用例会把已 import 的 `flashagent.runtime.tools` logger 置
  `disabled`；该用例的 `log_records` fixture 只加 handler/setLevel，不复位 `disabled`；
- 归因证据（`preexisting_failure_pollution.log`）：
  - 基线 d13db76：`tests/test_migration_dialects.py` 先跑 → 同样 1 failed；
  - 本卡提交：同样两文件 → 同样 1 failed；顺序反过来 → 28 passed；standalone → 1 passed；
  - 同基线并行卡 `v1.2/w2-1-migration`（独立分支、无 canary 改动）的 PG 全量矩阵
    同样只红这一条（`docs/evidence/v12_w2_1/postgres_matrix.log`）。
- 处置：属于测试隔离问题（W1-1 测试侧），不在本卡范围；未在本卡顺手改它，以免与
  W1-1/W2-1 卡的文件冲突。本卡相关面（canary/契约/SEC-005）全绿。

## 6. 契约与门禁

- `tests/test_openapi_contract_sync.py` + `tests/test_sec005_audit_before_after.py`：
  **4 passed / 2 skipped**（skip 为本机缺 `pg_dump` 的升级链路用例），API 形状未变；
- 相关回归套件（cfg008 canary / v112 config-publish / groups-canary / 契约 / SEC-005）：
  **44 passed / 2 skipped**（`related_suites.log`）；
- 凭据扫描：`secret_values=6` / `hits=0` / **verdict=NONE**（`leak_check.log`）。

## 7. 复跑

```bash
bash docs/evidence/v112_fix_bug002/scripts/replay.sh green      # 5 passed
bash docs/evidence/v112_fix_bug002/scripts/replay.sh baseline   # 4 failed / 1 passed
bash docs/evidence/v112_fix_bug002/scripts/replay.sh related    # 44 passed / 2 skipped
bash docs/evidence/v112_fix_bug002/scripts/replay.sh mut1       # … mut2 mut3 mut4 mut5
bash docs/evidence/v112_fix_bug002/scripts/replay.sh contract   # 4 passed / 2 skipped
bash docs/evidence/v112_fix_bug002/scripts/replay.sh matrix     # PG 全量
bash docs/evidence/v112_fix_bug002/scripts/replay.sh leak       # 凭据扫描
```

## 8. 边界与已知语义

- 终态 `complete` 的语义是「**全部成员成功应用**」：`succeeded ⇔ true`，
  `stopped/failed ⇒ false`。这与既有失败用例（`test_cfg008_canary_rollout.py` 的
  `stopped.progress.complete is False`）保持一致，避免把「停车」说成「完成」。
- 终态计数以 `results_json` 为唯一事实源；若历史灰度在 `results_json` 中缺少某成员条目，
  该成员按 `not_applied` 计（不会回读 Runtime 当前状态 —— 那正是 BUG-002 的根因）。
- 非终态（`pending/pilot_applied/expanding`）行为完全不变。
