# v1.1.2 FIX-BUG002 证据包：灰度终态计数固化（与 status 一致）

- 卡片：`t_10f69fa5`（[v1.1.2][FIX-BUG002] 灰度终态计数固化）
- 分支 / 提交：`v1.1.2/fix-bug002`
  - `7f1f4a0` 代码 + 证伪用例（基线 backend main `d13db76`）
  - 本证据包 + 工程日志（`docs/fix_log_backend_v112_fix_bug002_20261127.md`）
- 缺陷依据：`docs/test_report_v112_verify.md` **BUG-002**（P2）
- 复跑入口：`scripts/replay.sh`（`green|baseline|related|mut1..mut5|contract|matrix|leak`）

## 1. 结论

| 门禁 | 结果 | 证据文件 |
|---|---|---|
| 新证伪用例（5 例） | **5 passed** | `new_tests_green.log` / `new_tests_green.xml` |
| 基线 `d13db76`（原样拷入同一用例） | **4 failed / 1 passed**（非终态守护例基线即绿） | `baseline.log` |
| 变异 M1：终态仍实时回算（`if False:`） | **4 failed / 1 passed** | `mutm1.log` |
| 变异 M2：快照读错状态源（applied→desired_set） | **4 failed / 1 passed** | `mutm2.log` |
| 变异 M3：终态 complete 恒 false | **3 failed / 2 passed** | `mutm3.log` |
| 变异 M4：非终态也冻结 | **1 failed / 4 passed** | `mutm4.log` |
| 变异 M5：去掉成功收口的结果补记 | **1 failed / 4 passed** | `mutm5.log` |
| 相关回归套件（canary 3 文件 + 契约 + SEC-005） | **44 passed / 2 skipped** | `related_suites.log` |
| 契约 + SEC-005 门禁 | **4 passed / 2 skipped**（skip = 本机无 `pg_dump` 的升级链路） | `contract.log` |
| PG 全量矩阵 | **1946 passed / 1 failed / 9 skipped**（1956 例，1137.38s）；唯一 failed 为**基线预存在**测试隔离问题（见 §4） | `pg_matrix.log` / `postgres_matrix.xml` |
| 用例数对账 | 基线 collect 1951 → 新提交 1956（**+5**，全部为本卡新用例） | 见 §4 |
| 凭据扫描 | `secret_values=6` / `hits=0` / **verdict=NONE** | `leak_check.log` |

## 2. 修复了什么（一句话）

`canary_payload()` 对终态（`succeeded/stopped/failed`）不再拿 Runtime 当前
`applied_version_id` 实时回算，而是读 `results_json`（完成时刻快照）；
`progress.complete` 终态下与 status 一致（`succeeded=true`、`stopped/failed=false`）；
成功收口时把「实际已应用但 results 仍是 desired_set」的成员补记为 `applied`，
保证 `succeeded` 的快照 `applied_count == member_count`。非终态实时口径不变。

## 3. 用例 ↔ 卡片要求对照（`tests/test_v112_fix_bug002_canary_counts.py`）

| 卡片要求 | 用例 |
|---|---|
| 终态灰度成员回滚后计数仍固化 | `test_succeeded_canary_counts_frozen_after_member_rollback`、`test_succeeded_multi_member_counts_frozen_after_rollback`、`test_stopped_canary_counts_frozen_after_member_rollback` |
| complete 与 status 一致 | 上述三例（succeeded→true / stopped→false）+ `test_succeeded_snapshot_settles_member_applied_before_batch` |
| 计数从 batches/results 固化（完成时刻快照） | 全部终态用例：`results[成员].status`、`batches[0].status` 与计数互相印证；快照 100% 用例锁住「补记」路径 |
| 非终态实时不回归 | `test_active_canary_counts_stay_live_before_terminal`（回滚后 0/1、advance 如实 `PILOT_NOT_APPLIED`） |

全部用例走真实链路：发布 → 建灰度 → 真实 `CONFIG_APPLIED` handler → advance；
「回滚」走 `POST /runtimes/{id}/config:apply` + 真实回执（不是直接改库）。

## 4. PG 全量矩阵与预存在失败归因

```
tests=1956  failures=1  errors=0  skipped=9  duration=1137.38s
```

唯一 `FAILED`：`tests/test_v12_w11_http_tool.py::test_acceptance_8_no_secret_leaks_into_result_or_logs`

- **不是本卡引入**：本卡只改 `console/services/canary_service.py`（只读模型）。
- **基线复现**：`d13db76` 上先跑 `tests/test_migration_dialects.py` 再跑该用例 → 同样 1 failed；
  本卡提交同样两文件 → 同样 1 failed；**顺序反过来 → 28 passed**；该用例 standalone → 1 passed。
- **根因**：`console/migrations/env.py` 的 alembic `fileConfig` 默认
  `disable_existing_loggers=True`，先跑过 alembic upgrade 的用例会把已 import 的
  `flashagent.runtime.tools` logger 置 `disabled`；该用例的 `log_records` fixture 只加
  handler/setLevel，不复位 `disabled` → 日志为空。
- **旁证**：同基线并行卡 `v1.2/w2-1-migration`（独立分支、无 canary 改动）的 PG 全量矩阵
  也只红这一条（`/opt/data/projects/flash-agent/backend/flash-agent-backend/docs/evidence/v12_w2_1/postgres_matrix.log`）。
- 明细：`preexisting_failure_pollution.log`（[A] 基线 / [B] 本卡同序 / [C] 反序 / [D] standalone / [E] 并行卡）。

**用例数对账**（无丢例）：基线 `d13db76` collect **1951**；本卡提交 collect **1956**
（`+5` = 本卡 5 例）。矩阵 1946+1+9 = 1956，与 collect 一致。

## 5. 变异说明

- **M1（终态实时回算）**：4 条终态用例全红 —— 证明回滚后计数确实由「快照」而不是 Runtime 决定。
- **M2（快照读错状态源）**：把 `_snapshot_counts` 的 `applied` 判据改成 `desired_set` → 4 红 ——
  证明计数来源就是 `results_json` 的每台结论。
- **M3（complete 恒 false）**：succeeded 三例红 —— 证明 `complete` 断言咬住「与 status 一致」。
- **M4（非终态也冻结）**：只有非终态实时用例红 —— 证明活跃灰度没有被一起冻结（不回归）。
- **M5（去掉结果补记）**：只有「快照 100%」用例红 —— 证明成功收口的补记是必要行为，
  否则 succeeded 会给出 `applied_count=1/2` 的新矛盾。

## 6. 复跑

```bash
bash docs/evidence/v112_fix_bug002/scripts/replay.sh green      # 5 passed
bash docs/evidence/v112_fix_bug002/scripts/replay.sh baseline   # 4 failed / 1 passed（基线）
bash docs/evidence/v112_fix_bug002/scripts/replay.sh related    # 44 passed / 2 skipped
bash docs/evidence/v112_fix_bug002/scripts/replay.sh mut1       # … mut2 mut3 mut4 mut5
bash docs/evidence/v112_fix_bug002/scripts/replay.sh contract   # 4 passed / 2 skipped
bash docs/evidence/v112_fix_bug002/scripts/replay.sh matrix     # PG 全量（含预存在 1 failed 归因见 §4）
bash docs/evidence/v112_fix_bug002/scripts/replay.sh leak       # secret_values=6 hits=0 verdict=NONE
```

> 脚本用**主仓 venv** 解释器 + `PYTHONPATH` 指向当前 worktree（worktree 里没有 `.venv`）；
> PG 连接从 `/opt/data/projects/flash-agent/secret/pg.env` 读取，未回显任何凭据。
