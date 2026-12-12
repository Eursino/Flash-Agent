# v1.2 W2-1 证据包：迁移 0016 —— `operation_type` CHECK 增 provision/deprovision

- 卡片：`t_a074762d`（[v1.2][W2-1] F1 迁移0016 operation_type）
- 分支：`v1.2/w2-1-migration`（基线 `d13db76`）
- 设计依据：`docs/design/v1.2/01_node_provisioning.md` §4.1/§4.3；`03_rollout_and_tasks.md` W2-1
- 工程日志：`docs/fix_log_backend_v12_w2_1_20261127.md`

## 1. 结论

| 门禁 | 结果 | 证据文件 |
|---|---|---|
| 本卡新用例（静态 4 + 真实 SQLite 1 + 真实 PG 1） | **6 passed** | `migration_roundtrip.xml` |
| `alembic heads` 单 head | **`0016_operation_type_provision (head)`**（唯一） | `alembic_heads.log` |
| SQLite 真实链路：v1.0 基线 → `--upgrade-source` 冻结链 0001..0016 → 降级 → 再升级 | **17 项检查 / 0 失败** | `sqlite_upgrade_source_roundtrip.log` |
| 迁移相关既有用例（`test_migration_dialects` + `test_migrate_sqlite_to_pg`） | **52 passed** | §4 命令 |
| PG 全量矩阵（单进程全序，修复前） | 1957 例 / 1 failed（`test_acceptance_8…` 日志顺序依赖）/ 0 errors / 8 skipped，1159.70s | `postgres_matrix.log` / `postgres_matrix.xml` |
| 基线对账（`d13db76` 干净 worktree 同命令全量） | 基线 1951 例 / **同一个 1 failed**；`failed_sets_equal=True`、`regressions_introduced=[]`、新增 6 例全绿 | `baseline_matrix.log` / `baseline_reconcile.txt` |
| 该 1 failed 的根因与修复 | 2 文件复现（`test_auth_rbac::test_login…` + 本用例）**3.45s 稳定复现**：Console 建 app 重配 logging（`disable_existing_loggers`）→ 模块 logger `disabled`。`log_records` fixture 补齐 `logger.disabled=False` / `logging.disable(NOTSET)` 并在拆卸时恢复 → 同命令 **58 passed** | `matrix_shard1.log`（含修复前红） |
| PG 全量分片并行矩阵（修复后，两片合并=全量） | 1957 例 = **1947 passed / 2 failed（均环境性，见下）/ 8 skipped**，584.86s + 645.74s | `matrix_shard1.log/.xml`、`matrix_shard2.log/.xml` |
| 上述 2 failed 的定性 | ① `test_def017_effective_first_hit_race::…mixed_effective_and_diff`（并发用例，双矩阵并行加压下不稳定，**单独复跑绿**）；② `test_openapi_contract_sync::test_contract_matches_live_app_spec[/opt/data/projects/flash-agent/docs/contracts/openapi.json]` —— **仓外项目级契约副本被并行卡改写**（`cmp` 与仓库副本 DIFF，属共享文件竞争，非本卡改动；本卡全序矩阵里该用例是通过的） | 复跑命令见 §4 |
| schema 基线 | 36 张表 / head 断言全绿；只改 CHECK，无表/列/索引增删 | 矩阵内 `test_migration_dialects`、`test_pg_matrix`、`test_pg_backup` |

> **关于矩阵里那 1 个 failed（既有问题，非本卡引入）**：
> `tests/test_v12_w11_http_tool.py::test_acceptance_8_no_secret_leaks_into_result_or_logs`
> 在全量顺序下 `caplog` 捕不到日志（断言 `sha256:` 落在空字符串上）；该用例**单独跑
> 1 passed**（0.23s），本卡不碰 runtime 日志链路。在 `d13db76` 干净 worktree 用同一命令
> 跑全量，**同一个用例同样失败**（`baseline_matrix.log`），对账 `failed_sets_equal=True`、
> `regressions_introduced=[]`。

## 2. 用例 ↔ 卡片要求对照（`tests/test_v12_w2_1_operation_type_migration.py`，6 例）

| 卡片要求 | 用例 |
|---|---|
| 单 head、号码为 0016 | `test_single_head_is_0016` |
| PG：只 DROP/ADD CHECK；约束名不写死（自动命名 vs ORM 命名两路建库都正确） | `test_pg_branch_drops_by_definition_and_adds_both_types` |
| SQLite：12 步重建 + 两条索引 + `user_version` 只在冻结链数据面 | `test_sqlite_branch_is_rebuild_with_indexes` |
| 模块 SQLite DDL 与 `scripts/sqlite_upgrade/ddl/0016_*.sql` 逐条一致（防漂移） | `test_frozen_chain_matches_module_sqlite_statements` |
| SQLite 升级/降级往返：新类型放行→拒回；行/索引/外键保留 | `test_sqlite_upgrade_downgrade_roundtrip` |
| PG 升级/降级往返：head 放行 provision、降到 0015 后被拒、再升回放行；约束名收敛为 `ck_fa_operations_type` | `test_pg_upgrade_and_downgrade_check_bounds` |

## 3. SQLite 真实链路（`sqlite_upgrade_source_roundtrip.log`）

探针脚本（一次性，未入库）真实执行：

1. 用归档 v1.0 DDL（`docs/sqlite_legacy/v1_0_baseline.sql`）造存量源库，写入 1 个
   `fa_runtimes` 与 1 条 `config_apply` Operation；
2. 调 `scripts/migrate_sqlite_to_pg.py --upgrade-source`：冻结链从 0001 逐条升到 **0016**
   （manifest sha256/语句数三重校验通过，原文库 sha256+mtime 前后不变）；
3. 副本校验：`destination_head=0016`、`0016 statements=7`、`integrity=ok`、
   `foreign_key_violations=0`、`PRAGMA user_version=16`、既有行保留、两条索引重建；
4. 约束行为：`provision` / `deprovision` 可写，`bogus_type` 被 CHECK 拒绝；
5. 降级（模块 `_SQLITE_DOWNGRADE`）：既有行保留、两索引仍在、`provision` 被拒、
   `config_apply` 仍可写；
6. 再升级：`provision` 恢复可写，行集 = `config_apply / config_apply / provision`（无丢失）。

## 4. 复跑

```bash
cd backend/flash-agent-backend
set -a && . ../../secret/pg.env && set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"

.venv/bin/python -m pytest -o addopts="" tests/test_v12_w2_1_operation_type_migration.py \
    -v --junitxml=docs/evidence/v12_w2_1/migration_roundtrip.xml
.venv/bin/python -m pytest -o addopts="" tests/test_migration_dialects.py \
    tests/test_migrate_sqlite_to_pg.py -q
.venv/bin/alembic -x db_url="$FA_TEST_PG_URL" heads | tee docs/evidence/v12_w2_1/alembic_heads.log
PYTHON=.venv/bin/python JUNIT_DIR=docs/evidence/v12_w2_1 bash scripts/test_matrix.sh postgres
```

## 5. 边界声明

- 未 push、未改 `main`（`main@d13db76` 未动）；未触碰前端。
- 未改 `operation_service.OPERATION_TYPES` / `OperationCreate`（W2-5 范围）。
- SQLite 运行期仍退役：本卡的 SQLite 分支只服务 `--upgrade-source` 存量库导入路径。
- 部署文档里的 `alembic_head=0014_backup_metadata` 属 0015 起的既有漂移，非本卡引入，未扩范围修改。
