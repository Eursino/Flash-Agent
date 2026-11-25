# 工程日志 · v1.1 W4-6 SQLite 退役与导入工具收敛（2026-11-25）

> 卡片：`t_b88dc10b` · 分支 `v1.1/w4-6` · 基线 `main@ab559ab` · commit `b882046`（未 push、未改 main）
> 相关文档：`docs/evidence/v11_w4_6/README.md`（删除清单 + 豁免登记 + 审计对账）

## 1. 交付范围

| 项 | 结果 |
|---|---|
| 删除运行时 SQLite 方言 | `console/db/dialect/sqlite.py`（959 行）、`console/db/dialect/sqlite_backup.py`（141 行）整体删除；registry 只注册 PostgreSQL |
| 迁移收敛 | 0001–0014 只产出 PostgreSQL DDL：删除 0001 的 SQLite 基线 DDL（781→426 行）、0002–0011 的方言分支与 SQLite 回退、0012 的 `TEXT+json_valid` 变体、0013/0014 的 `PRAGMA user_version` 旁路 |
| ORM/JSON | `models.py` 删除 17 处 `CheckConstraint("json_valid(...)")`；`json.py` 删除 `json_valid` 门面；`fleet.py` 去掉恒真包装 |
| 错误/容量 | `errors.py` 只保留 PG 分类（psycopg/SQLSTATE）；`storage.py` 删除 sqlite3 解包与文件级探测 |
| 配置/入口 | `config.py` 删除 SQLite 默认 URL（`FA_DATABASE_URL` 必须是 `postgresql+psycopg://`）；`main.py` 未配置 URL 时不在导入期构造 app |
| 备份/迁移脚本 | `backup_restore_drill.py` 只保留 PG 演练；`migrate_and_bootstrap.py` 只接受 postgresql 并去掉 fsguard 调用 |
| 存量导入能力（保留） | `scripts/migrate_sqlite_to_pg.py` 保留 SQLite **只读**导入；原复用 `dialect.sqlite_backup.verify_backup` 改为工具自带 `verify_sqlite_source()`（`mode=ro`） |
| 测试面 | 删除 8 个 `sqlite_only` 套件 + 7 个 `sqlite_only` 用例；conftest 只接受 `postgres` 矩阵；E2E/OpenAPI 导出改 PG |
| 文档 | `docs/FlashAgent_Console_SQLite_schema_v1.sql` 标 **DEPRECATED**（仅历史归档） |

## 2. 审计对账（`scripts/audit/audit_sqlite_coupling.py`）

| 指标 | 基线 `ab559ab` | 本卡 | 说明 |
|---|---:|---:|---|
| 产品 blocking | 166 | **10** | 8 = 导入工具只读 SQLite（豁免 §2.1）；2 = PG `/ready` 的 `user_version: None` 字段形状（豁免 §2.2） |
| 产品 adapter | 57 | 23 | fsguard/历史探针/导入工具 |
| 产品 review | 13 | 13 | fsguard（历史导入工具 CLI，豁免 §2.3） |
| 业务层 adapter | 0 | **0** | `--max-business-adapter 0` 通过 |

复跑：`.venv/bin/python scripts/audit/audit_sqlite_coupling.py --max-product-blocking 10`

## 3. 验证

- **PostgreSQL 全量矩阵**：见 §4（`pg_matrix_w4_6.log` / `pg_matrix_w4_6.xml`）。
- **迁移门禁**：`tests/test_migration_dialects.py` — 14 迁移单 head `0014_backup_metadata`、PG DDL 无 `PRAGMA/json_valid/AUTOINCREMENT/BLOB`、迁移源码无方言分支。
- **唯一化门禁**：`tests/test_pg_only_runtime.py` — base.py 无 SQLite 符号、业务层 0 直依赖、fsguard 引用白名单只剩自身、PG `/ready` 版本源 = `alembic_version`。
- **导入工具**：`tests/test_migrate_sqlite_to_pg.py`（7 项校验、故意篡改 1 行被 content_fingerprint 抓出、`--resume` 幂等、`--rollback`）。

## 4. PG 矩阵数字

- 命令：`FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=… pytest -m "not sqlite_only" --junitxml=…`（每用例独立 schema，`public` 未触碰；`FA_PG_DUMP_BIN`/`FA_PG_RESTORE_BIN` 走 `docs/evidence/v11_w3_4/scripts/shim/` 的容器内 pg_dump/pg_restore 转发，口令不出本机）
- 服务器：PostgreSQL **16.16**（Debian 16.16-1.pgdg12+1，x86_64）
- 结果：**1399 collected / 1397 passed / 2 skipped / 0 failed / 0 errors**（815.70s ≈ 13m36s）
  - 证据：`docs/evidence/v11_w4_6/pg_matrix_w4_6.log`、`pg_matrix_w4_6.xml`
  - 2 条 skip 的实测原因（JUnit `skipped message`）：
    1. `tests/test_fs_guard.py::test_f_type_read_is_unsigned` —— 64 位平台上 `c_long`/`c_ulong` 读数一致，无法复现符号位问题（环境性跳过）；
    2. `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[/opt/data/profiles/backend_dev/cache/docs/contracts/openapi.json]` —— 参数化传入的**仓外副本**路径不存在（仓内 `docs/contracts/openapi.json` 副本用例已实跑通过）。
- 说明：本卡首轮矩阵（主体提交后未跑完的那次，沿用 `t_b88dc10b` 的日志）暴露了 13 条**按退役前行为写**的用例（入口 1 / fsguard 2 / fs_guard 2 / pg_error_mapping 2 / 导入工具造数 6 ERROR），已在 §6 逐条修正后重跑；本 §4 是修正后的干净数字。

## 5. 交接与边界

- 未 push、未改 `main`（main 仍为 `ab559ab`）。
- 历史证据探针（`scripts/probes/probe_*`）保留原文但随 SQLite 退役不再可执行（已在豁免登记 §2.4 说明）。
- `docs/deployment/*` 的运维措辞更新属 W4-3；本卡保证**代码与默认值**层面不再出现「SQLite 默认部署」。

## 6. W4-6b 收尾（卡片 `t_6419c6d1`，不改退役主体）

主体 `b882046` 之后，收尾只做「护栏 + 证据」，产品逻辑零变更：

| # | 收尾项 | 变更 | 验证 |
|---|---|---|---|
| 1 | 入口死分支 | `deploy/entrypoint-console.sh`：`sqlite*` 由「放行」改为 **fail-closed exit 2**（文案指向 `scripts/migrate_sqlite_to_pg.py`），删掉「sqlite:/// 是合法取值」广告与「SQLite=本地盘守卫」的迁移提示 | `tests/test_entrypoint_shell.py` **14 passed**（新用例 `test_entrypoint_rejects_sqlite_url_and_points_to_import_tool`：exit 2、未跑迁移/uvicorn、URL 不回显） |
| 2 | 矩阵脚本死 job | `scripts/test_matrix.sh`：删除 `run_sqlite`（conftest 已拒收 `FA_TEST_DB_DIALECT=sqlite`，该 job 必然红）；默认参数改为 `postgres`，`sqlite`/`both` 显式 exit 2 并说明已下线 | `bash -n` 通过；实际矩阵用本脚本的 PG 形式执行（§4） |
| 3 | 残留 docstring | `console/db/base.py`、`console/db/backup.py`、`console/db/dialect/contracts.py`（`StorageProfile`、`WRITE_SEEN_KEY`）、`scripts/migrate_sqlite_to_pg.py`：把「过渡期实现在 `dialect/sqlite.py`/`sqlite_backup.py`」改为「已随 W4-6 删除；只读校验在导入工具内」 | 文案级；PG 全量矩阵照跑 |
| 4 | 孤儿测试夹具 | `tests/test_info05_read_after_write.py`：删除只服务于已删 `sqlite_only` 用例的 `slow_commit`（它 import 已删的 `console.db.dialect.sqlite.GatedSession`）与随之无用的 `sqlite3`/`pytest`/`Path` import、`COMMIT_DELAY_SECONDS` | 同文件 1 passed；耦合审计 `test_hits` 118 → **117** |
| 5 | 陈旧契约用例 | `tests/test_fsguard_cli_redaction.py`、`tests/test_fs_guard.py`、`tests/test_pg_error_mapping.py`：把按**退役前**行为断言的用例改为现口径 —— (a) PG 路径「不得调用 fsguard」→ 断言不出现 fsguard 日志；(b) SQLite DSN 由「被 fsguard 拦」→「方言闸 exit 2 + 指向导入工具」；(c) 启动期不再跑 SQLite 本地盘守卫（断言不调用 + `/health` 200）；(d) 删除 `sqlite3.OperationalError` 分类用例（`errors.classify` 只剩 PG 分类） | `test_fsguard_cli_redaction.py` 6 passed、`test_fs_guard.py` / `test_pg_error_mapping.py` 全绿（原先 6 条红） |
| 6 | 导入工具源库造数 | `tests/test_migrate_sqlite_to_pg.py::_seed_sqlite` 不再 `alembic upgrade` 一个 SQLite 文件（W4-6 后迁移只产出 PG DDL，必然 `alembic upgrade` 失败），改为 ORM metadata 在 SQLite 建 36 张 `fa_*` 表 + 手工 stamp `alembic_version` = 代码 head（满足 preflight `source_head_matches_code`） | 6 个受影响文件定向复验 **140 passed / 1 skipped**（原先 6 条 ERROR） |
| 7 | 审计复核 | `--max-product-blocking 10` 仍通过 | `product_blocking=10`、`product_adapter=23`、`product_review=13`、`business_adapter=0`、`files_with_product_hits=16`（`audit_after_w4_6b.json`） |

**已知残留（转 W4-3）**：`deploy/docker-compose.yml` / `deploy/Dockerfile.console` 的开发默认仍是 `FA_DATABASE_URL=sqlite:////data/…`。该默认在 `b882046` 之后已跑不起来（`migrate_and_bootstrap.py` 只接受 postgresql），但修正要同时决定开发环境的 PG 服务拓扑（compose 里没有 postgres 服务），属部署卡范围。

