# 工程日志：v1.2 F1 W2-1 —— 迁移 0016：`operation_type` CHECK 增 provision/deprovision

- 卡片：`t_a074762d`（[v1.2][W2-1] F1 迁移0016 operation_type）
- 分支：`v1.2/w2-1-migration`（基线 `d13db76`，F2 W1-1..4 已合入 main）
- 设计依据：`docs/design/v1.2/01_node_provisioning.md` §4.1/§4.3（扩展 `operation_type`
  而非新增信封）、`docs/design/v1.2/03_rollout_and_tasks.md` W2-1
- 日期：2026-11-27（UTC）

## 1. 范围与结论

| 要求 | 落地 |
|---|---|
| `operation_type` CHECK 增 `provision`/`deprovision` | `console/migrations/versions/0016_operation_type_provision.py`（`revision=0016_operation_type_provision`，`down_revision=0015_audit_runtime_id`） |
| SQLite + PG 双方言可执行 | PG：动态 `DROP CONSTRAINT` + `ADD CONSTRAINT`；SQLite：12 步表重建（SQLite 不能改 CHECK） |
| 单 head | `alembic heads` → `0016_operation_type_provision (head)`（唯一） |
| 配套 `sqlite_upgrade` DDL | `scripts/sqlite_upgrade/ddl/0016_operation_type_provision.sql`（7 条语句）+ `manifest.json`（sha256/语句数/head） |
| schema 基线不漂移 | 只改 CHECK；ORM `CheckConstraint` 同步取值集合；无新增/删除表、列、索引、触发器 |
| 升降级往返 | SQLite：真实 v1.0 库经 `--upgrade-source` 冻结链升到 0016 → 降级 → 再升级全绿；PG：head → 0015 → head 全绿 |

## 2. 关键决策

1. **迁移号顺延为 0016**。v1.2 设计文档写「迁移 0015」，但 0015 已被审计 W1-4
   （`0015_audit_runtime_id`）占用；本卡开工前 `git rebase main` 确认单 head 为
   0015，顺延到 0016。
2. **PG 侧不写死约束名**。0001 是内联 CHECK，PG 服务端自动命名为
   `fa_operations_operation_type_check`（本卡在测试服务器 PG16 实测），而 ORM
   `console/db/models.py` 里叫 `ck_fa_operations_type`。若按名字 drop，`create_all`
   建库与迁移建库会有一条路漏删（旧约束仍在 → provision 仍被拒）。因此 drop 走
   `pg_get_constraintdef(c.oid) LIKE '%operation_type%'` 的 `DO` 块，`to_regclass`
   按 `search_path` 解析（PG 矩阵的隔离 schema 同样正确）。
3. **SQLite 侧走 12 步重建**。SQLite 不支持修改既有 CHECK，必须新建同构表 → 逐列拷贝 →
   DROP 旧表 → RENAME → 重建 `idx_operation_status` / `idx_operation_runtime`。SQLite
   运行期已在 v1.1 W4-6 退役，该分支只服务 `scripts/sqlite_upgrade`
   （`--upgrade-source` 升级 v1.0 存量库副本），因此本模块**不加入**
   `tests/test_migration_dialects.py::DIALECT_MODULES`（那份列表是 0001–0012 的
   冻结快照，其「迁移源码无方言分支」断言不适用于本卡）。两处 SQLite DDL（模块
   `_SQLITE_UPGRADE` 与冻结文件）由用例逐条比对，防止漂移。
4. **降级遇到新类型行会显式失败**。旧 CHECK 装不下 `provision`/`deprovision` 行：
   PG 的 `ADD CONSTRAINT` 会因既有行违约而报错，SQLite 的拷贝 INSERT 同样报错。
   这是正确的失败（不静默丢行）；运维口径：先清理/迁移这些行再降级。
5. **只改 schema，不改 API 面**。`console/services/operation_service.py::OPERATION_TYPES`
   与 `console/api/schemas.py::OperationCreate` 的白名单属于 W2-5（provision_service +
   `POST /runtimes/{id}:provision`）范围，本卡不动 —— 否则会出现「API 可以建
   provision Operation 但没有 payload 校验/审计」的半成品。

## 3. 变更清单

| 文件 | 变更 |
|---|---|
| `console/migrations/versions/0016_operation_type_provision.py` | 新增迁移：PG `_PG_UPGRADE`/`_PG_DOWNGRADE`，SQLite `_SQLITE_UPGRADE`/`_SQLITE_DOWNGRADE`，按方言分派 |
| `console/db/models.py` | `Operation.__table_args__` 的 `ck_fa_operations_type` 取值集合追加 `provision`/`deprovision`（与迁移同口径） |
| `scripts/sqlite_upgrade/ddl/0016_operation_type_provision.sql` | 新增 7 条 SQLite 语句（重建表 + 两索引 + `PRAGMA user_version = 16`） |
| `scripts/sqlite_upgrade/manifest.json` | `head_revision` → 0016；追加 revision 条目（statements=7、sha256=`66f72656…8a58`）；provenance 说明补 0016 |
| `tests/test_v12_w2_1_operation_type_migration.py` | 新增 6 例：单 head / PG 分支语义 / SQLite 重建语义 / 冻结链一致性 / 真实 SQLite 往返 / 真实 PG 往返 |
| `tests/test_migration_dialects.py`、`tests/test_pg_matrix.py`、`tests/test_pg_backup.py` | 7 处硬编码 head 断言跟随 0016 |

## 4. 语义与不变量

1. **只动 CHECK**：列序/类型/默认值/外键/唯一约束/两条索引/JSON 形状门禁与 0001 完全一致；
   `sqlite_autoindex_fa_operations_1/2`（PK + UNIQUE）在重建后仍在（`PRAGMA foreign_key_check`
   显示 0 违规）。
2. **行数据零丢失**：SQLite 重建逐列 `INSERT ... SELECT`；证据里既有 `config_apply` 行
   在升级、降级、再升级后都还在。
3. **约束真的生效**：升级后 `provision`/`deprovision` 可写、`bogus_type` 被拒；降级后
   `provision` 被拒、`config_apply` 仍可写（PG 与 SQLite 两侧都实测）。
4. **外键仍指向本表**：`fa_operation_events.operation_id` 的 `REFERENCES fa_operations`
   在重建后未被改名污染（drop-then-rename 顺序保证）。
5. **冻结链是唯一 SQLite 事实源**：`manifest.json` 的 head/sha256/语句数与文件必须三对齐，
   否则 `--upgrade-source` fail-closed（本卡实测校验通过）。

## 5. 验证（详见 `docs/evidence/v12_w2_1/README.md`）

| 门禁 | 结果 | 证据 |
|---|---|---|
| 新用例 | 6 passed | `migration_roundtrip.xml` |
| `alembic heads` | 1 个：`0016_operation_type_provision (head)` | `alembic_heads.log` |
| SQLite 真实链路（v1.0 → 0016 → 降级 → 再升级） | 17 项检查 0 失败 | `sqlite_upgrade_source_roundtrip.log` |
| 迁移相关既有用例（dialects + sqlite_to_pg） | 52 passed | 见 §5 命令 |
| PG 全量矩阵 | 1957 例 / **1 failed（既有顺序依赖，基线同红）** / 0 errors / 8 skipped，1159.70s；基线 `d13db76` 同命令 1951 例 / 同 1 failed，`regressions_introduced=[]` | `postgres_matrix.*`、`baseline_matrix.log`、`baseline_reconcile.txt` |

复跑：

```bash
set -a && . ../../secret/pg.env && set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"

.venv/bin/python -m pytest -o addopts="" tests/test_v12_w2_1_operation_type_migration.py -v
.venv/bin/python -m pytest -o addopts="" tests/test_migration_dialects.py tests/test_migrate_sqlite_to_pg.py -q
.venv/bin/alembic -x db_url="$FA_TEST_PG_URL" heads
PYTHON=.venv/bin/python JUNIT_DIR=docs/evidence/v12_w2_1 bash scripts/test_matrix.sh postgres
```

## 6. 边界与交接

- 未 push、未改 `main`（`main@d13db76` 未动）；未触碰前端。
- 未改 `console/services/operation_service.py` / `console/api/schemas.py`（W2-5 范围）。
- **文档漂移（既有，非本卡引入）**：`docs/deployment/02_console.md`、
  `docs/deployment/README.md` 等仍写 `alembic_head=0014_backup_metadata`（0015 引入时
  即未更新）。本卡不扩范围修改部署文档，建议发布波次统一刷新。
- 后续 W2-2..7 串行依赖本卡的单 head 迁移链。
