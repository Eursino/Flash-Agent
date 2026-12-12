# W4-6 · SQLite 退役与导入工具收敛（G7）— 删除清单 + 豁免登记

> 卡片：`t_b88dc10b`（[v1.1][W4-6] SQLite 退役与导入工具收敛）
> 分支：`v1.1/w4-6`，基线 `main@ab559ab`（W4-1 审查通过合入后的 HEAD）
> 裁决：D1=A（Console 主库全量迁移 PostgreSQL，SQLite 退役）
> 设计依据：`docs/design/v1.1/04_rollout_and_tasks.md` W4-6、`01_postgresql_migration.md` §7/§9、`03_coupling_inventory.md`

## 1. 删除清单（每条均给出据）

### 1.1 运行时方言实现（整块删除）

| 文件 | 规模 | 依据 |
|---|---:|---|
| `console/db/dialect/sqlite.py` | 959 行 | W3-7 已把 SQLite 专属路径（写闸/`BEGIN IMMEDIATE`/PRAGMA/busy_timeout/fsguard 调用/`user_version`）全部收敛到本文件；SQLite 退役后无运行时消费者 |
| `console/db/dialect/sqlite_backup.py` | 141 行 | sqlite3 Online Backup API（`create_backup`/`restore_backup`）只服务过渡期回归与 SQLite 演练；**只读**校验能力已在本卡移入导入工具（见 §2.1） |

配套收口：

- `console/db/dialect/__init__.py`：registry 只注册 PostgreSQL（`sqlite://` 等一律 `ValueError` fail-closed）；删除 `local_database_path`（唯一调用点 `skill_backfill_service.default_snapshot_dir` 改为 PG 口径默认目录）。
- `console/db/dialect/contracts.py`：`SUPPORTED_SCHEMES = ("postgresql",)`，删除 `SQLITE_SCHEME`、删除已无调用点的 `json_valid` 契约方法。
- `console/db/dialect/postgres.py`：删除 `json_valid` 实现（PG 恒真的兼容形状随 `fleet.py` 调用点一起下线）与随之无用的 `sa_true` import。
- `console/db/errors.py`：异常分类只剩 PG 一支（`sqlite3.Error` 分支与 `SQLITE_PROFILE` 引用删除）；`driver_error_types()` 只返回 psycopg 基类。
- `console/db/storage.py`：删除 sqlite3 专属 `unwrap_sqlite_error` / `is_disk_full_error` / `is_busy_error` / `database_file` / `assert_engine_storage`（PG 的磁盘满映射走 `errors.classify` 的 `53100`；容量预检走 `profile.assert_capacity`）。
- `console/db/models.py`：删除 17 处 `CheckConstraint("json_valid(...)")`（只在 SQLite 渲染 DDL 时有效；PG 的 `jsonb_typeof` CHECK 由迁移承担）。
- `console/api/routes/fleet.py`：删除 `json_valid(...)` 包装（PG 下恒真），`case(...)` 简化为直接 `json_text(...)`。
- `console/config.py`：`database_url` 不再有 SQLite 默认值（原 `sqlite:///./var/flash_agent_console.db`）→ 必须显式配置 `postgresql+psycopg://`，否则配置期 fail-closed（错误文案不回显 URL）。
- `console/migrations/env.py`：删除 `sqlite` 方言的 `check_same_thread/timeout` 与连接期 PRAGMA 事件，只保留 PG 的 `connect_timeout`。

### 1.2 迁移收敛（0001–0014 只产出 PostgreSQL DDL）

| 迁移 | 变更 |
|---|---|
| `0001_initial.py` | 删除整段 SQLite 基线 DDL（`_DDL`）与 `PRAGMA user_version`；`_ddl_statements()` 只返回 PG DDL（781 → 426 行） |
| `0002`–`0011`（10 个） | 删除 `if dialect == postgres ... return` 分支与 SQLite 回退 DDL/`PRAGMA user_version`，函数体只保留 `_PG_UPGRADE`/`_PG_DOWNGRADE` 循环 |
| `0012_skill_model.py` | 删除 `_labels_json_column(dialect)` 的 SQLite 变体（`TEXT + json_valid`）与方言分支，只产出 `JSONB + jsonb_typeof` |
| `0013`/`0014` | 删除 `_stamp_user_version()`（`PRAGMA user_version` 旁路）；版本事实源 = `alembic_version` |

### 1.3 脚本 / 备份 / 探针

| 文件 | 变更 | 依据 |
|---|---|---|
| `scripts/backup_restore_drill.py` | 整块删除 `--dialect sqlite` 演练（SQLite 在线备份/恢复/空机恢复全链路）；`--dialect` 只剩 `postgres` 且为默认 | PG 备份链路（pg_dump/pg_restore）自 W3-4 起是唯一实现 |
| `scripts/migrate_and_bootstrap.py` | `SUPPORTED_BACKENDS = ("postgresql",)`；删除 fsguard 调用与 SQLite 默认 URL；SQLite URL 现在 exit 2 并指向导入工具 | 迁移只对 PG 执行（SQLite 迁移 DDL 已删除） |
| `scripts/probes/probe_write_gate_hol.py` | 删除 | 专门探测 SQLite 进程内写闸 HOL，写闸随方言退役 |
| `scripts/probes/probe_writegate_12w.py` | 删除 | 12 并发写探针依赖 SQLite 写闸语义 |

### 1.4 测试面（`sqlite_only` 套件与用例）

整文件删除（原均标 `pytestmark = pytest.mark.sqlite_only`）：

| 测试文件 | 覆盖的 SQLite 语义 |
|---|---|
| `tests/test_db_schema.py` | SQLite DDL 与 `docs/FlashAgent_Console_SQLite_schema_v1.sql` 逐字节基线对比 |
| `tests/test_backup.py` | sqlite3 在线备份/校验/恢复 |
| `tests/test_write_gate_config.py` | 写闸超时配置 |
| `tests/test_def005_writegate_lifetime.py` | 写闸生命周期 |
| `tests/test_storage_failclosed.py` | sqlite3 busy/disk-full 文案映射 |
| `tests/test_review_fixes.py` | C-01/C-02 的 sqlite3 异常解包与写闸细节 |
| `tests/test_skill_model_schema.py` | 0012 的 SQLite DDL 变体断言 |
| `tests/test_dialect_registry.py` | SQLite profile 的 URL→profile、PRAGMA 基线、写闸、sqlite 备份契约 |

单用例删除（`@pytest.mark.sqlite_only`）：

| 文件 | 用例 | 原因 |
|---|---|---|
| `tests/test_info05_read_after_write.py` | `test_created_test_run_is_visible_immediately_after_202` | 用 sqlite3 直连库文件佐证落库 |
| `tests/test_review_r2_fixes.py` | `test_n01_health_unblocked_during_long_write` | 用 `_WRITE_GATE.acquire` 模拟长写占用 |
| `tests/test_def017_effective_first_hit_race.py` | `test_lazy_init_inside_a_write_request_still_works` | 断言 `holds_write_gate` |
| `tests/test_console_api.py` | `test_ready_reports_wal_and_schema` | 断言 `/ready` 的 WAL/`user_version` |
| `tests/test_cm003_r1_fixes.py` | `test_status_and_tag_filters_use_indexes` | `EXPLAIN QUERY PLAN` 是 SQLite 索引语义 |
| `tests/test_entrypoint_shell.py` | `test_entrypoint_sqlite_url_goes_straight_to_historical_import_tool` | 入口不再有 SQLite 分支（**W4-6b 收尾**：入口对 `sqlite*` 改为 fail-closed，用例改名为 `test_entrypoint_rejects_sqlite_url_and_points_to_import_tool`，断言 exit 2 + 指向导入工具） |
| `tests/test_script_entrypoints.py` | `test_migrate_and_bootstrap_runs_without_pythonpath`、`test_cli_database_url_wins_over_env`、`test_backup_restore_drill_runs_without_pythonpath` | 三者都以 SQLite 文件库为被测对象（迁移/SQLite 演练） |

配套测试面改造：

- `tests/conftest.py`：`FA_TEST_DB_DIALECT` 只接受 `postgres`（传 `sqlite` 直接 RuntimeError）；`db_url` 恒为 PG 隔离 schema；删除 SQLite 临时库分支。
- `tests/test_migration_dialects.py`：`test_sqlite_branch_still_exists` → `test_migration_source_has_no_sqlite_branch`（AST 断言可执行字符串里无 `PRAGMA`/`json_valid`）；`_ddl_statements()` 不再接受方言参数。
- `tests/test_pg_only_runtime.py`：`FSGUARD_IMPORTERS` 收敛为只剩 `console/db/fsguard.py` 自身；删除 `sqlite_backup` 位于 dialect 包的断言。
- `tests/test_fs_guard.py`、`tests/test_fsguard_cli_redaction.py`：**取消** `sqlite_only` 标记（fsguard 保留为历史导入工具专用 CLI，PG 矩阵继续覆盖它）。
- `pyproject.toml`：移除 `sqlite_only` marker。
- `tests/e2e/harness.py`：E2E Console 改用 PG 隔离 schema（不再建 SQLite 文件）。
- `tests/test_openapi_contract_sync.py` / `scripts/export_openapi.py`：导出契约用 PG URL（只建 Engine，不连库）。

## 2. 保留（豁免登记）

### 2.1 `scripts/migrate_sqlite_to_pg.py` — 唯一保留的 SQLite **只读**能力（必需）

- 用途：存量 v1.0 SQLite 生产库 → PostgreSQL 的一次性导入（`--source/--target/--dry-run/--resume/--rollback`）。
- 只读保证：连接串 `sqlite:///file:<path>?mode=ro&immutable=1&uri=true`（不加锁、不建 WAL、不改 mtime）；`verify_sqlite_source()` 用 `file:<path>?mode=ro` 做 `integrity_check`/`foreign_key_check`。
- 本卡变更：原本复用 `console.db.dialect.sqlite_backup.verify_backup`（随之删除），改为工具内自带的 `verify_sqlite_source()`，**只保留了只读校验**，写能力的 `create_backup`/`restore_backup` 不再存在。
- 审计命中（**豁免**）：`sqlite3_import` 1 / `sqlite3_api` 2 / `pragma` 2 / `backup_api` 3 = **8 处 blocking**。

### 2.2 `console/db/dialect/postgres.py` — 2 处 `user_version` 命中（字段形状兼容，非 SQLite 执行）

`/ready` 的 `database` 块保留 `user_version: None` 字段（v1.0 响应形状兼容；PG 的版本事实源是 `alembic_version`）。审计规则按字符串命中，**不是** SQLite 执行路径。

### 2.3 `console/db/fsguard.py` + `console/db/guard_switch.py` — 历史导入工具专用 CLI

- 运行时/迁移脚本都不再引用 fsguard（`FSGUARD_IMPORTERS` 门禁只剩自身）。
- 保留原因：操作员在跑 `scripts/migrate_sqlite_to_pg.py` 前可用 `python -m console.db.fsguard --database-url sqlite:////data/flash_agent_console.db` 检查源库是否落在本地盘（历史库的物理位置排查）；`guard_switch` 是无第三方依赖的纯解析模块，被 `console/config.py` 使用（与 SQLite 无关）。
- 审计命中：`fs_guard` review 11 + adapter 2、`guard_switch` review 1（`review` 级，不构成 blocking）。

### 2.4 历史证据探针（不参与运行，不再可执行）

`scripts/probes/probe_{concurrency,def003_def001,def005_concurrency,def006_def004,def017_template_crud,def017r2_first_hit_race,fix_evidence,m05_m06_evidence,review_r5_fixes}.py` 各 1 处 `sqlite_url`（adapter 级），是既往卡片的取证脚本，保留原文作为证据归档。`scripts/backfill_skill_model.py`（3 处 adapter）同理（历史上只对 SQLite 库跑）。它们不进入任何入口。

## 3. 审计对账（`scripts/audit/audit_sqlite_coupling.py`）

| 指标 | 基线 `ab559ab` | 本卡完成后 | 说明 |
|---|---:|---:|---|
| 产品代码 blocking | **166** | **10** | 10 = §2.1 的 8（导入工具）+ §2.2 的 2（字段形状） |
| 产品代码 adapter | 57 | 23 | 全是 §2.3/§2.4 的保留项与历史探针 |
| 产品代码 review | 13 | 13 | fsguard（§2.3） |
| 业务层 adapter（`console/api`/`services`/`control`/`runtime`） | 0 | **0** | 门禁 `--max-business-adapter 0` 通过 |
| 测试代码命中 | 216 | 117 | `sqlite_only` 套件删除后剩余的是 fsguard 测试与迁移工具/契约测试；117 = 主体 118 减去 W4-6b 清掉的 INFO-05 孤儿 `import sqlite3` |
| 有产品命中的文件 | 44 | 16 | — |

复跑命令：

```bash
cd backend/flash-agent-backend
.venv/bin/python scripts/audit/audit_sqlite_coupling.py --markdown
.venv/bin/python scripts/audit/audit_sqlite_coupling.py --max-product-blocking 10   # 本卡登记的豁免上限
```

## 4. 文档口径

- `docs/FlashAgent_Console_SQLite_schema_v1.sql`：文件头加 **DEPRECATED**（v1.1 W4-6），仅作历史归档；产品 schema 基线是 `docs/schema_postgres_v1.1.sql`。
- `console/config.py`、`scripts/migrate_and_bootstrap.py`、`scripts/export_openapi.py` 不再有 SQLite 默认 URL：文档里「SQLite 默认部署」的写法失去代码依据（部署文档由 W4-3 统一更新，本卡只保证代码/默认值层面不再出现 SQLite 默认）。

## 5. 验证

- PG 全量矩阵：**1399 collected / 1397 passed / 2 skipped / 0 failed / 0 errors**（815.70s，PostgreSQL 16.16；证据 `pg_matrix_w4_6.log` / `.xml`，数字与 skip 原因见 feat log §4）。
- 迁移静态门禁：`tests/test_migration_dialects.py`（14 个迁移单 head + 无 SQLite 构造 + 无方言分支）。
- 唯一化静态门禁：`tests/test_pg_only_runtime.py`（base.py 无 SQLite 符号、business 层 0 直依赖、fsguard 引用白名单、PG `/ready` 版本源）。
- 导入工具：`tests/test_migrate_sqlite_to_pg.py`（PG 矩阵内，7 项校验/故意篡改/resume/rollback）。

## 6. W4-6b 收尾（卡片 `t_6419c6d1`）

退役主体（commit `b882046`）之后只做护栏与证据，**不改产品逻辑**：

| 项 | 变更 | 验证 |
|---|---|---|
| 入口死分支收敛 | `deploy/entrypoint-console.sh`：`sqlite*` 从「放行」改为**拒绝**（exit 2，文案指向 `scripts/migrate_sqlite_to_pg.py`）；删除「sqlite:/// 是合法取值」的广告；迁移前提示不再写「SQLite=本地盘守卫」 | `tests/test_entrypoint_shell.py` 14 passed（含 `test_entrypoint_rejects_sqlite_url_and_points_to_import_tool`：exit 2 + 不跑迁移/uvicorn + 不回显 URL） |
| 矩阵脚本死 job | `scripts/test_matrix.sh`：删除 `run_sqlite`（conftest 已拒收 sqlite 方言，该 job 必然红）；默认参数改 `postgres`，`sqlite`/`both` 显式 exit 2 | `bash -n` 通过；PG 矩阵按本脚本形式执行 |
| 残留 docstring | `console/db/base.py`、`console/db/backup.py`、`console/db/dialect/contracts.py`（`StorageProfile` / `WRITE_SEEN_KEY`）、`scripts/migrate_sqlite_to_pg.py`：把「过渡期实现在 `dialect/sqlite.py`/`sqlite_backup.py`」改成「已随 W4-6 删除，只读校验在导入工具内」 | 文案级改动，PG 全量矩阵照跑 |
| 孤儿测试夹具 | `tests/test_info05_read_after_write.py`：删除只被已删 `sqlite_only` 用例使用的 `slow_commit` fixture（import 已删的 `console.db.dialect.sqlite.GatedSession`）及无用 `sqlite3`/`pytest`/`Path` import、`COMMIT_DELAY_SECONDS` | 同文件 1 passed；耦合审计 test_hits 118 → 117 |
| 陈旧契约用例 | `tests/test_fsguard_cli_redaction.py` / `tests/test_fs_guard.py` / `tests/test_pg_error_mapping.py`：PG 路径「不得调 fsguard」→ 断言无 fsguard 日志；SQLite DSN「被 fsguard 拦」→「方言闸 exit 2 + 指向导入工具」；启动期断言不再调 SQLite 本地盘守卫；删除 `sqlite3.OperationalError` 分类用例 | 三文件全绿（原先 6 条红） |
| 导入工具源库造数 | `tests/test_migrate_sqlite_to_pg.py::_seed_sqlite`：不再 `alembic upgrade` SQLite 文件（迁移只产出 PG DDL），改为 ORM metadata 建 36 张 `fa_*` 表 + 手工 stamp `alembic_version`=代码 head | 6 条 ERROR → 全绿；定向复验 140 passed / 1 skipped |
| 审计对账复核 | `--max-product-blocking 10` 仍通过：`product_blocking=10`、`product_adapter=23`、`product_review=13`、`business_adapter=0`、`files_with_product_hits=16` | `audit_after_w4_6b.json`（本次运行） |
| PG 全量矩阵 | PG 16.16 全量重跑（修掉主体后未跑完/暴露的退役前契约用例） | **1397 passed / 2 skipped / 0 failed**（1399 collected，815.70s），见 `pg_matrix_w4_6.log` / `.xml` |

**已知残留（不属本卡，转 W4-3 部署口径）**：`deploy/docker-compose.yml` 与 `deploy/Dockerfile.console` 仍写 `FA_DATABASE_URL=sqlite:////data/…` 作为开发默认。该默认在 `b882046` 之后**已经跑不起来**（`migrate_and_bootstrap.py` 只接受 postgresql），但修正它需要同时决定开发环境的 PG 服务拓扑（compose 里没有 postgres 服务），属部署卡范围；本卡只保证**入口**不再宣称 sqlite 可启动。

