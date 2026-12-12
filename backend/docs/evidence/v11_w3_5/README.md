# v1.1 W3-5 · CI 方言矩阵运行手册

> 设计依据：`docs/design/v1.1/01_postgresql_migration.md` §9.1（方言矩阵）、§9.2（分类）、§9.3（新增用例）。
> **发布基线以 PG 全量为准**：PG job 出现任何 failed 即阻断发布；SQLite job 失败同样阻断，
> 但允许登记「随 SQLite 路径退役而消失」的豁免（W4 退役卡维护）。

## 1. 两条 job

| job | 命令 | 标记过滤 | 目标 |
|---|---|---|---|
| SQLite 过渡期回归 | `scripts/test_matrix.sh sqlite` | `-m "not pg_only"` | 过渡期快速回归（SQLite 语义仍有效） |
| PostgreSQL 全量（发布基线） | `scripts/test_matrix.sh postgres` | `-m "not sqlite_only"` | 真实 PG16 全量 |

一条命令跑两条：`PYTHON=.venv/bin/python scripts/test_matrix.sh both`。

## 2. 凭据与 PG 环境

- 凭据文件：`/opt/data/projects/flash-agent/secret/pg.env`（权限 `0600`，**不入库**），
  含 `PG_HOST/PG_PORT/PG_DATABASE/PG_OWNER_USER/PG_OWNER_PASSWORD`。
- 脚本默认从 `../../secret/pg.env`（相对后端仓库根）读取并拼出
  `FA_TEST_PG_URL`；也可显式传入：

  ```bash
  export FA_TEST_PG_URL='postgresql+psycopg://flashagent_owner:<pwd>@192.168.112.55:5432/flashagent?sslmode=disable'
  PYTHON=.venv/bin/python scripts/test_matrix.sh postgres
  ```

- 测试库要求：PG ≥ 15（实测 16.16）、已装 `vector` 扩展（启动预检必需）、
  `public` 可为空；**每个用例一个独立 schema（`t_<hex>`），结束 `DROP SCHEMA ... CASCADE`**，
  不写 `public`，因此可与其它环境共用同一库。
- 明文连接：测试服务器 `192.168.112.55` 非 localhost 且 `sslmode=disable`，
  矩阵下由 `tests/conftest.py` 自动设 `FA_ALLOW_INSECURE_PG=1`（生产仍 fail-closed）。
- 备份类用例需要 `pg_dump`/`pg_restore`（16.x）。本机未装 PG 客户端时，
  这些用例自动 skip；可配命令前缀转发（见 W3-4 证据 §3.3）：

  ```bash
  export FA_PG_DUMP_BIN='ssh <host> docker exec -i <pg-container> pg_dump'
  export FA_PG_RESTORE_BIN='ssh <host> docker exec -i <pg-container> pg_restore'
  ```

## 3. 标记约定

| 标记 | 含义 | 用法 |
|---|---|---|
| `sqlite_only` | 仅 SQLite 语义有效（文件库/WAL/写闸/PRAGMA/DDL 基线） | 文件级 `pytestmark`；W4 随 SQLite 退役删除 |
| `pg_only` | 仅 PG 语义有效（真实 PG 用例） | 文件级 `pytestmark` |
| `pg` | 需要真实 PG（无 `FA_TEST_PG_URL` 时 skip） | 与 `pg_only` 同时使用 |

SQLite 专属文件（§9.2 的 6 个）：`test_fs_guard.py`、`test_db_schema.py`、`test_backup.py`、
`test_def005_writegate_lifetime.py`、`test_write_gate_config.py`、`test_storage_failclosed.py`。
另有少量**单测级** SQLite 断言用单用例标记（如 `test_console_api.py::test_ready_reports_wal_and_schema`）。

## 4. 每个用例的库隔离（conftest）

- `FA_TEST_DB_DIALECT`（默认 `sqlite`）：`sqlite` → 临时文件库；`postgres` → 独立 schema。
- PG 侧 URL 通过查询参数 `options=-csearch_path=<schema>` 注入（libpq 参数，alembic 与应用引擎都生效）；
  alembic 的 `Config` 会做 configparser 插值，URL 里的 `%` 会被转义成 `%%`。
- `upgrade()` 每个用例一次（实测 0.23s/schema，14 条迁移）。
