# v1.1 W3-7 · PG 唯一化 + SQLite 运行时路径移除（证据包）

- **卡片**：`t_f9458477`｜**基线**：backend `main@b6f68e9`（W3-ep 之后，双 dialect，PG 全量 1298/0）
- **分支**：`v1.1/w3-7`（隔离 worktree），commit **`8371709`**（实现）+ **`e962af9`**（裸驱动 handler 归位）——**未 push、未改 main**
- **裁决**：D1=A（PostgreSQL 唯一发布目标）；SQLite 仅剩「过渡期回归方言 + 历史库导入源」
- **PG 环境**：`secret/pg.env`（凭据只进进程环境，本包 0 命中）

---

## 1. 范围落地（04 W3-7 五条验收）

| # | 验收口径 | before | after | 证据 / 门禁 |
|---|---|---|---|---|
| 1 | `console/db/base.py` 无 PRAGMA/写闸 | 30+ 个 SQLite 符号 re-export（`_WRITE_GATE`/`GatedSession`/`read_pragmas`/`write_gate_timeout_ms`…） | 数据类：`console/db/base.py` 只剩 `Base` + 7 个**只委托 profile** 的门面；SQLite 符号 0 | `tests/test_pg_only_runtime.py::test_base_facade_has_no_sqlite_dependency`、`::test_base_module_no_longer_exports_sqlite_symbols` |
| 2 | `backup.py` 只走 `pg_dump`/`pg_restore` | `sqlite3` Online Backup API（`create_backup`/`verify_backup`/`restore_backup`/`database_path`）与 PG 实现同文件 | `console/db/backup.py` 无 `sqlite3`、无 PRAGMA/sqlite_master；`BackupResult` 默认值改 `postgresql`/`custom`。sqlite3 实现**整体搬到** `console/db/dialect/sqlite_backup.py`（过渡期方言专用，W4-6 删除） | `::test_backup_module_is_postgres_only`、`::test_sqlite_backup_implementation_lives_in_dialect_package`；SQLite 回归 `tests/test_backup.py` 5 passed（导入改指方言模块） |
| 3 | `/ready` 返回 PG 字段；版本追踪以 `alembic_version` 为唯一源 | PG profile 已返回 PG 字段；但业务层 `console/api/errors.py` 仍 `import sqlite3`、写前容量预检直连文件级 helper | `/ready` 侧 PG 字段用例原样通过；**运行时 SQLite 读取点清零**：`api/deps.py` 写前预检改 `profile.assert_capacity`（SQLite=fail-closed 507；PG=只在启动/备份告警，避免每写请求跑 `pg_database_size`）；`api/errors.py` 不再 import `sqlite3`，裸驱动 handler 的类型清单由 `console/db/errors.driver_error_types()` 提供（顺带覆盖裸 `psycopg.Error`） | PG 矩阵 `tests/test_pg_matrix.py::test_ready_reports_postgres_fields`、`test_pg_backup.py::-ready` 通过；`::test_api_dependency_uses_dialect_capacity_contract`、`::test_postgres_profile_uses_alembic_version_only` |
| 4 | `fsguard` 仅历史导入工具引用 | `deploy/entrypoint-console.sh` 自己在 shell 里按 `sqlite*` 前缀再跑一次 `python -m console.db.fsguard`；`console/config.py`（每个进程必 import）依赖 `fsguard.parse_guard_switch` | 入口**不再调用 fsguard**（只保留 URL 方言闸）；守卫唯一运行时外入口 = `scripts/migrate_and_bootstrap.py`（alembic 写库前）；开关解析搬到方言中立的 `console/db/guard_switch.py`（fsguard 保留 re-export） | `::test_fsguard_referenced_only_by_historical_import_tool_and_dialect`（白名单：import 工具 + `dialect/sqlite.py` + 自身）、`::test_container_entrypoint_does_not_invoke_fsguard`；探针 `entrypoint_sqlite fsguard 1→0`（§4） |
| 5 | 顺带清 R3 两 MINOR（m-6 / m-7） | 空串/非法 scheme 落 SQLAlchemy traceback；entrypoint shell 分支无 CI 用例 | 迁移脚本 `validate_database_url()` 先行拒绝（exit 2 + 中文、不回显 URL）；入口对 空/未设置/空白/非法 scheme 也 exit 2；新增 `tests/test_entrypoint_shell.py`（14 例，PATH shim 真跑入口 + 真跑迁移脚本） | §4 before/after 表；两矩阵均含该文件（非 sqlite_only） |

**与 W4-6 的边界（本卡未删任何 SQLite 测试）**：SQLite 专属实现现在只集中在下面三处，W4-6 按清单整块删除即可：

| 文件 | 内容 | W4-6 动作 |
|---|---|---|
| `console/db/dialect/sqlite.py` | PRAGMA/WAL/写闸/`BEGIN IMMEDIATE`/busy_timeout/fsguard 调用/`user_version` | 随 sqlite profile 删除；`base.py` 门面已无需改动 |
| `console/db/dialect/sqlite_backup.py` | sqlite3 Online Backup API（本卡从 `backup.py` 迁入） | 整文件删除 |
| `console/db/fsguard.py` + `console/db/storage.py`（文件级部分） | 本地盘守卫/文件空间 | 随历史导入工具下线删除 |
| `tests/test_backup.py`、`test_db_schema.py`、`test_write_gate_config.py`、`test_def005_writegate_lifetime.py`、`test_dialect_registry.py` 等 `sqlite_only` 文件 | 过渡期回归（本卡只把 import 指向方言模块，用例语义未改） | 按清单删除 + 每条豁免登记 |

---

## 2. 双矩阵（发布基线 = PG）

| 矩阵 | 命令 | 结果 | 耗时 | 产物 |
|---|---|---|---|---|
| **PostgreSQL 16.16 全量** | `FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=…<owner>… pytest -o addopts="" -m "not sqlite_only" tests/` | **1320 passed / 0 failed / 7 skipped / 185 deselected** | 804.17s | `pg_matrix.log` / `pg_matrix.xml` |
| **SQLite 过渡期回归** | `pytest -o addopts="" -m "not pg_only" tests/` | **1465 passed / 0 failed / 3 skipped / 44 deselected** | 529.75s | `sqlite_matrix.log` / `sqlite_matrix.xml` |

- 两矩阵的 7/3 skip 与基线同源（本机缺 `pg_dump`/`pg_restore` 客户端、平台相关豁免）。
- 新增用例：`tests/test_pg_only_runtime.py`（9 例，静态门禁）+ `tests/test_entrypoint_shell.py`（14 例）。
- **基线对账**：SQLite 矩阵若**不加** `-m "not pg_only"`，会跑出 3 failed + 4 errors —— 全部是 `tests/test_pg_matrix.py` / `test_pg_error_mapping.py` 里带 `pg_only` 标记、无 PG 环境时本应被过滤的用例。同一命令在基线 `b6f68e9` 上**逐条同红**（`baseline_pg_marked_in_sqlite.log`：`3 failed, 17 passed, 4 errors`，FAILED/ERROR 集合与本卡完全一致），非本卡引入。

---

## 3. 审计（`scripts/audit/audit_sqlite_coupling.py`）

| 指标 | before `b6f68e9` | after `e962af9` |
|---|---|---|
| `product_blocking` | 168 | 166 |
| 业务层（`console/api`/`services`/`control`/`runtime`）blocking 命中 | **4**（`console/api/errors.py` ×3：`import sqlite3` + 2 处 handler 签名） | **1** |
| `business_adapter` | 0 | 0 |

- 唯一残留业务层命中是 `console/api/routes/fleet.py:112` 的 `json_valid(target, Runtime.applied_config_json)` —— 这是**契约门面调用**（`console.db.json.json_valid` → `profile.json_valid`），规则正则按名字误报；PG 上渲染为恒真表达式，`test_cm003_cm006_runtime_filters.py` 的 PG 用例在原过滤器语义下通过。
- `product_blocking` 只降 3 是因为新文件 `dialect/sqlite_backup.py` 把 sqlite3 命中**搬进**了允许区域（`console/db/dialect/`），符合「SQLite 逻辑单点收敛」的设计目标。

---

## 4. R3 MINOR 复验（before/after，可复跑探针）

探针：`scripts/probe_m6_m7.py`（PATH 记录型 shim + 真实迁移脚本；**不连库**、不回显 DSN）。
baseline = `.worktrees/review-w3-r3@b6f68e9`，fix = 本卡 worktree。

### m-6 空串 / 非法 scheme

| 输入 | before（b6f68e9） | after |
|---|---|---|
| `migrate_and_bootstrap --database-url ""` | exit **1**，`[fsguard] SKIP …` + **Traceback** | exit **2**，`[db-url] ERROR FA_DATABASE_URL 为空…拒绝启动（fail-closed）` |
| `--database-url "   "` | exit 1 + Traceback | exit 2 + 「为空」 |
| `--database-url mysql://…` | exit 1 + Traceback | exit 2 + 「方言 'mysql' 不受支持」 |
| `--database-url not-a-url` | exit 1 + Traceback | exit 2 + 「无法解析为合法的数据库 URL」 |
| entrypoint `FA_DATABASE_URL=""` | exit **0**（继续迁移，无诊断） | exit **2** + 「为空」，不跑迁移 |
| entrypoint 变量**未设置** | exit 2，裸 shell 报 `parameter not set` | exit 2 + 同一中文文案（优雅） |
| entrypoint `mysql://` | exit **0**（继续迁移） | exit **2** + 「方言不受支持（scheme=mysql）」 |

四种非法输入均：`Traceback=false`、`credential_echo=false`（探针 JSON `m6_m7_before.json` / `m6_m7_after.json` 字段直读）。

### m-7 入口 shell 分支 CI 守护

`tests/test_entrypoint_shell.py`（删掉了「只开发证据脚本」的盲区）：

- PG DSN → 不调用 fsguard、到达迁移与 uvicorn、输出无口令；
- SQLite URL → 入口**也不**调用 fsguard（守卫在迁移工具内，见 §1-4）；
- 迁移失败 → 入口同码退出且**不**起 uvicorn；
- 空 / 未设置 / 空白 / 非法 scheme → exit 2 + 中文 + 无 traceback + 不着 log；
- 迁移脚本侧 4 例同样的 m-6 断言。
- 同一文件在两矩阵都跑（非 `sqlite_only`），因此 shell 分支从此有 CI 拦截。

---

## 5. 复跑命令

```sh
# PG 发布基线（凭据只从 secret/pg.env 读；不落盘）
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=${PG_SSLMODE}"
<venv>/bin/python -m pytest -o addopts="" -m "not sqlite_only" --junitxml=pg.xml tests/

# SQLite 过渡期回归
<venv>/bin/python -m pytest -o addopts="" -m "not pg_only" --junitxml=sqlite.xml tests/

# m-6 / m-7 before/after（不影响任何库）
<venv>/bin/python docs/evidence/v11_w3_7/scripts/probe_m6_m7.py --repo <worktree> --out m6_m7.json

# 静态门禁
<venv>/bin/python -m pytest tests/test_pg_only_runtime.py tests/test_entrypoint_shell.py
```

---

## 6. 凭据

- 证据目录（本包全部文件）对 `PG_OWNER_PASSWORD` / `PG_APP_PASSWORD` 扫描 **0 命中**；
- 改动面（`console/ tests/ scripts/ deploy/ shared/ runtime/ docs/`）同口径 **0 命中**；
- 代码内出现的 `W37-Probe-Secret` / `W37-Only-Test-Dsn` 为**合成占位口令**（用于证明「URL 内容不回显」），非任何环境凭据。

## 7. 预算

卡片 7200s；两张矩阵 ~1334s + 定向/复验 ~700s + 探针 ~60s，未触发预算预警。
