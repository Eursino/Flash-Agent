# 证据包：v1.3 BE-RETIRE-DELETE 收尾（t_913c9ce8）

前卡 `t_b89ab7c1` 预算耗尽（150/150）但**主体代码已提交** `e85855a`（方案甲退役删除 +
B3/B4 文案 + 迁移 0018）。本卡是**收尾卡**：不做功能改动，只把 B4 文案/新 head 导致的
**7 条陈旧断言**对齐、跑门禁、落证据。

- **分支**：`v1.3/retire-delete`，worktree `/opt/data/projects/flash-agent/.worktrees/t_b89ab7c1`
- **基线**：`c4a670b`（`v1.2.1/token-units-fix2` 证据提交）—— 独立 detached worktree
  `.worktrees/t_b89ab7c1_before`，未改基线树
- **主体提交**：`e85855a`（前卡 `t_b89ab7c1`，本卡不重做）
- **收尾提交**：`c270023`（本卡：4 个测试文件的陈旧断言 + 契约重导出）
- **数据库**：测试服务器真实 PostgreSQL 16.16（`FA_TEST_PG_URL` 来自 `secret/pg.env`，只进子进程 env），每用例独立 `t_<hex>` schema
- **解释器**：主仓 `.venv`（Python 3.13.5），`PYTHONPATH=<worktree>`

**结论**：7 条红 → 绿；全量 PG 矩阵 2495 passed / 8 skipped / 0 failed（junit `errors=0 failures=0`，1289.65s）；契约两副本 md5
`3065c9a90c35c4e2525263a0f52d3fda`；凭据真实值命中 `0`。

---

## 1. 7 条红的根因（都不是产品缺陷）

| 用例 | 现象 | 根因 | 修正（只改断言） |
|---|---|---|---|
| `test_migration_dialects::test_single_head` | `heads == ['0017_operation_type_provision']` 断言失败 | `e85855a` 新增迁移 `0018_canary_version_snapshot`，head 顺延 | 期望值改 `0018_canary_version_snapshot` |
| `test_migration_dialects::test_pg_fresh_install_roundtrip` | 全新建库后 `alembic_version` 断言失败 | 同上（head 变了） | 同上 |
| `test_pg_backup::test_pg_capacity_and_ready_shape` | `/health.database.alembic_head` 断言失败 | 同上 | 同上（同文件 `test_pg_backup_restore_drill` 有一条**潜伏**同款断言，一并改） |
| `test_pg_matrix::test_ready_reports_postgres_fields` | `/ready` 里找不到 `0017_…` | 同上 | 同上 |
| `test_pg_matrix::test_migration_roundtrip_in_isolated_schema` | upgrade/downgrade 往返 head 断言失败（2 处） | 同上 | 同上 |
| `test_test_feedback_round1::test_cr002_context_window_out_of_range[2047]` / `[1048577]` | 断言 `"2048~1048576" in message` 失败，实际文案 `context_window_tokens 必须在 2K（2048）~1M（1048576）` | B4 文案人性化（`humanize_token_limit`，K=1024/M=1048576 双写） | 断言改 `2K（2048）~1M（1048576）`（**实际渲染值**，不是任务描述里的 `2048~1M（…）`） |

判定口径：断言里的**精确整数一个都没删**（`2K（2048）`/`1M（1048576）`），只是跟着 B4
的双写文案走；功能逻辑、判定边界、审计口径均未改动（`c270023` 只碰 `tests/` 与
`docs/contracts/openapi.json`）。

## 2. 收尾改动面（`c270023`）

| 文件 | 变更 |
|---|---|
| `tests/test_migration_dialects.py` | 2 处 head 断言 → `0018_canary_version_snapshot` |
| `tests/test_pg_backup.py` | 2 处 `alembic_head` 断言 → `0018_canary_version_snapshot`（含一条 latent） |
| `tests/test_pg_matrix.py` | 3 处 head 断言 → `0018_canary_version_snapshot` |
| `tests/test_test_feedback_round1.py` | CR-002 越界文案断言 → `2K（2048）~1M（1048576）`（注释同步） |
| `docs/contracts/openapi.json` | 前卡重导出后**未提交**的产物落盘（retire 端点 + B3/B4 文案 + `config_version_no` 可空） |

## 3. 文件索引

| 文件 | 内容 | 结论 |
|---|---|---|
| `baseline_probe.log` | 同一探针 @ 基线 `c4a670b` | retire `404`、`publish_keys` 无 B3 字段、越界文案 `393728 is greater than the maximum of 393216` |
| `fix_probe.log` | 同一探针 @ `e85855a` | retire `200`（body=`retired`）、退役后 delete `204`、`distribution_mode=direct`、越界文案 `393728 超过上限 384K（393216）` |
| `baseline_new_tests.log` | 新用例 @ 基线 | `ImportError: humanize_token_limit`（功能不存在，红得有据） |
| `baseline_v112_history_test.log` | D10 历史灰度用例 @ 基线 | 旧口径 `CANARY_HISTORY` blocker 成立 |
| `postgres_matrix_attempt1_7failed.log` / `.xml` | 全量矩阵 @ `e85855a`（收尾前） | **2503 例 / 7 failed**（全部为上表陈旧断言）+ 8 skipped |
| `postgres_matrix_attempt2_1flake.log` / `.xml` | 全量矩阵 @ `c270023` | **2503 例 / 1 failed**：`test_groups_canary::test_group_members_and_batch_publish` 503 `DB_BUSY`（重试耗尽，见 §4） |
| `isolated_groups_canary_run1.log` / `run2.log` | 该文件隔离复跑 2 次 @ `c270023` | **4 passed ×2** ⇒ 非回归 |
| `postgres_matrix.log` / `postgres_matrix.xml` | 全量矩阵 @ `c270023`（第 3 轮） | **2495 passed / 8 skipped / 0 failed**（junit `errors=0 failures=0`，1289.65s） |
| `targeted_stale_assertions.log` | 7 条原红用例定点复跑 | **7 passed** |
| `targeted_regression.log` | 6 个受影响文件定向回归 | **190 passed** |
| `credential_scan.log` | 改动面 + 本目录凭据真实值扫描（`secret/*.env` 6 个 needle） | `real_value_hits=0` |
| `scripts/probe_v13_baseline.py` | 表现型探针（两棵树同一份文件，**不断言**） | — |
| `scripts/credential_scan.py` | 凭据扫描器（只打印 `文件:行号`） | — |

## 4. 偶发单红的归因（不是本卡回归）

第 2 轮矩阵唯一红：`POST /runtime-groups/{id}/publish` 返回
`503 {"code":"DB_BUSY","message":"数据库并发冲突（重试已耗尽）"}`，即
`console/api/errors.py` 的 `CONFLICT_RETRY` 分支（`40001/40P01` 未被有界重试消化）。
三条独立证据说明与 `c270023` 无关：

1. 该用例在 **attempt1 同一份特性代码（`e85855a`）** 的全量矩阵里绿（`.xml` 中
   `<testcase classname="tests.test_groups_canary" name="test_group_members_and_batch_publish" time="1.992" />`，
   收尾提交只改了测试断言与契约 JSON，未碰任何产品代码）；
2. 隔离复跑该文件 **4 passed ×2**；
3. 失败点是 PG 并发冲突（重试耗尽），测试服务器同时有并行卡在跑矩阵 —— 属并发负载抖动
   （同类现象见 §「全量矩阵的偶发单红」既有记录）。

第 3 轮全量矩阵即取 0 failed。

## 5. 主体抽查（`e85855a` 已含，本卡只核实不重做）

| 面 | 证据 | 结论 |
|---|---|---|
| 退役端点 | `fix_probe.log`：`POST /api/v1/config-versions/{id}/retire` | `200` + body `retired`（基线 404） |
| 退役守卫 | `tests/test_v13_retire_delete.py` A1/A2 段（引用/活跃灰度/状态门槛/RBAC） | 全绿；409 `VERSION_RETIRE_PROTECTED` 带 `blockers`+`guidance` |
| 方案甲（历史灰度解绑） | `fix_probe.log`：`delete_with_history_blockers=["VERSION_STATUS_PROTECTED"]`（基线含 `CANARY_HISTORY`）；迁移 0018 `config_version_id` 可空 + `config_version_no` 快照 | 历史终态流水不再锁死版本实体，流水仍可读 |
| 退役后可删 | `fix_probe.log`：`delete_after_retire=204` | `retired` 走既有 D10 删除 |
| 模板可删 | `tests/test_v13_retire_delete.py::test_published_version_never_used_retires_then_deletes_and_template_goes` | 删尽版本后 `TEMPLATE_IN_USE` 解除（真实链路） |
| 审计（SEC-005） | 同上用例：`config.version.retire` 的 `before_sha256 = content_hash(version_snapshot)` | 退役前摘要 + 显式「不再生效」 |
| B3 下发口径 | `fix_probe.log`：`publish_keys` 含 `distribution_mode` / `affected_summary`；`distribution_mode=direct` | 直发「影响 N 个 Runtime」/ 灰度「待灰度批次下发」 |
| B4 文案 | `fix_probe.log`：`393728 超过上限 384K（393216）` | 人类口径 + 精确整数双写 |
| 迁移单 head | `test_migration_dialects::test_single_head` 绿；`scripts/sqlite_upgrade/manifest.json.head_revision=0018_canary_version_snapshot` | 单 head 成立 |

## 6. 复现命令

```bash
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd /opt/data/projects/flash-agent/.worktrees/t_b89ab7c1
# 定点（7 条原红）
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_test_feedback_round1.py::test_cr002_context_window_out_of_range \
  tests/test_migration_dialects.py::test_single_head \
  tests/test_migration_dialects.py::test_pg_fresh_install_roundtrip \
  tests/test_pg_backup.py::test_pg_capacity_and_ready_shape \
  tests/test_pg_matrix.py::test_ready_reports_postgres_fields \
  tests/test_pg_matrix.py::test_migration_roundtrip_in_isolated_schema
# 全量 PG 矩阵
PYTHONPATH=$PWD JUNIT_DIR=$PWD/docs/evidence/v13_retire_delete \
  PYTHON=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  bash scripts/test_matrix.sh postgres
```

## 7. 边界与遗留

- 本卡**只改测试断言 + 提交前卡未提交的契约导出**，不新增/修改任何产品代码路径。
- 契约的**项目级副本**（`/opt/data/projects/flash-agent/docs/contracts/openapi.json`）是并行卡的
  共享文件；本卡记录跑矩阵时的 md5，合入 main 后应再导出一次（前端据此生成类型）。
- `docs/evidence/v13_retire_delete/postgres_matrix_attempt*.log` 保留为「为什么重跑」的留痕。
- 基线 worktree `.worktrees/t_b89ab7c1_before` 已按卡要求清理（`git worktree remove --force`）；
  需要复跑基线时用 `git worktree add <path> c4a670b` 重建即可。
- `postgres_matrix_attempt1_7failed.*` 的失败头含 `db_url` fixture 值（带 PG 口令 —— pytest
  打印失败用例 traceback 的固有行为，不是工具回显），落证据前已用 `***REDACTED***` 替换；
  重扫 `credential_scan.log` 为 `real_value_hits=0 / verdict=CLEAN`。
