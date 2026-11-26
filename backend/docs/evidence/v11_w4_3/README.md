# v1.1 W4-3 证据包 · 部署文档 PG 化 + compose 拓扑 + 残留 MINOR

- **任务卡**：`t_1327417c` · `[v1.1][W4-3] 部署文档PG化+compose拓扑+残留MINOR`
- **分支**：`v1.1/w4-3`，基线 `main@42e5b55`（未 push、未改 `main`）
- **本卡 commit**：`a5bc9c3`（MINOR 修复 + 用例）、`5f7ead7`（compose/文档）、证据 commit 见 `git log`
- **环境**：Python 3.13（后端 venv）+ PostgreSQL 16.16（`secret/pg.env` 注入，每用例独立 schema）
- **设计依据**：`docs/design/v1.1/04_rollout_and_tasks.md` W4-3、`01_postgresql_migration.md` §8/§10

## 0. 结论

| 项 | 结果 |
|---|---|
| compose / Dockerfile PG 拓扑 | **完成**：`postgres`（pgvector/pgvector:pg16）+ `postgres-data` 本地卷 + initdb 建 `vector`；console `FA_DATABASE_URL` 由 `FA_PG_*` 拼出；**SQLite 默认 URL 已移除**（镜像里也没有了） |
| 部署/运维文档 PG 化 | **完成**：02/08/09/10/07/01/00/README（两处）+ 新增 `11_sqlite_to_pg_migration.md`；「SQLite 默认部署」表述 **0 处** |
| W4-1h R1 MINOR（旧版 `_migrate_run` 无 `source_head`） | **修复**：自举 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`；补列失败收敛为可操作 `MigrationError`（不再裸 `UndefinedColumn`） |
| 新用例前红后绿 | 同一份测试文件：基线 `42e5b55` **1 failed**（`assert 1 == 0`，工具 exit 1）→ 本卡分支 **1 passed** |
| `tests/test_migrate_sqlite_to_pg.py` | **25 passed**（34.71s） |
| PG 全量矩阵（`-m 'not sqlite_only'`） | **1413 passed / 8 skipped / 0 failed**（1421 collected，809.79s，`MATRIX_EXIT=0`；JUnit `tests=1421 failures=0 errors=0 skipped=8`） |
| 8 个 skip 的处置 | 6 个是「本机无 pg_dump/pg_restore 客户端」→ 用 W3-4 的 ssh→docker exec shim 重跑相关文件：**18 passed**（`pg_backup_shim.log`）；其余 2 个是既有边界（64 位平台 `c_long` 符号位、`cache/docs/contracts/openapi.json` 副本不存在——仓库内副本已测） |
| 文档/compose 静态验证 | `docs_compose_probe.json`：compose 12 项检查全 true、4 个必填变量逐个 fail-closed、文档引用脚本/flag 全部存在、SQLite 默认表述 0 → `issues: []` |
| 凭据 | `leak_scan_w4_3.json`：真实口令值扫描 30 个文件 **0 命中**（含明文 DSN 正则） |

> 环境限制（如实）：本机无 `docker compose` 子命令、也无法拉取 `python:3.13-slim` /
> `pgvector/pgvector:pg16` 镜像，因此 **compose 未实跑、镜像未实构建**。compose 的验证口径是
> 「PyYAML 严格解析（重复 key 报错）+ 手写 `${VAR}/${VAR:-d}/${VAR:?}` 插值子集 + 引用路径存在性 +
> 拓扑断言」，脚本为 `scripts/probe_w4_3_docs_compose.py`，输出 `docs_compose_probe.json`。
> Dockerfile 只做静态审阅（未 build）。

---

## 1. 三项范围与证据映射

| # | 范围 | 落地 | 证据 |
|---|---|---|---|
| 1 | compose/Dockerfile PG 拓扑 | `deploy/docker-compose.yml`：新增 `postgres` 服务（镜像、`postgres-data` 本地卷、`./postgres/initdb` 只读挂载、`pg_isready` healthcheck、仅 `expose 5432`、`-c synchronous_commit=on`、口令 `${FA_PG_PASSWORD:?}`），console `FA_DATABASE_URL=postgresql+psycopg://${FA_PG_USER}:${FA_PG_PASSWORD}@postgres:5432/${FA_PG_DB}` + `depends_on: postgres(service_healthy)`；`deploy/postgres/initdb/01_extensions.sql` 建 vector；`deploy/Dockerfile.console` 删除 SQLite 默认 URL、新增 PGDG `postgresql-client-16`（`ARG PG_MAJOR`）供在线备份进程内 `pg_dump/pg_restore`；`deploy/.env.example` 增 `FA_PG_*`、删写闸遗留变量 | `docs_compose_probe.json`（12 项 compose 断言 + 插值后的 DSN 脱敏展示） |
| 2 | 部署/运维文档 PG 化 | 02 §1/§2.2/§4/§5/§6、08 §1/§2.5/§5/§8、09 §2（SQLSTATE→HTTP 全量对照）、10 §F、07 §7、01 §3（PG 前置）、00 §5/§2/§3、两处 README；新增 11 章存量迁移指南（`--upgrade-source` / WAL 前置 / `--rollback --yes` / resume 指纹 / 退出码 / 失败对照） | `docs_compose_probe.json` 的 `doc_script_refs_missing=[]`、`sqlite_default_claims=[]`；逐文件 diff（`git show 5f7ead7 --stat`） |
| 3 | W4-1h R1 MINOR | `scripts/migrate_sqlite_to_pg.py`：`METADATA_SOURCE_HEAD_COLUMN` + `PgTarget.metadata_columns()` / `ensure_metadata_source_head_column()` / `_metadata_ready()`；`metadata_tables()`、`ensure_metadata_table()`、`record_meta()` 三处入口惰性自举 | `legacy_meta_before.txt` / `legacy_meta_after.txt`（见 §2）、`migrate_tests.xml` |

## 2. MINOR 前/后对照（真实 PG，非 mock）

探针 `scripts/probe_legacy_meta.py`：建一个**旧版结构**的 `_migrate_run`（4 列，无 `source_head`），
分别用基线与本卡分支的 `PgTarget` 读元数据 / 写元数据。

| 侧 | `metadata_tables()` | `record_meta()` | 事后列 |
|---|---|---|---|
| 基线 `42e5b55` | `UndefinedColumn: column "source_head" does not exist` | `InFailedSqlTransaction`（同一事务已被打挂） | `done_at/rows/sha256/table_name` |
| 本卡 | Ok（返回 1 行，`source_head=None`）+ `[info] … 已幂等补列` | Ok | `done_at/rows/sha256/source_head/table_name` |

回归用例 `test_legacy_metadata_table_self_heals_source_head` 覆盖三条命令路径：

1. `--resume`：补列后按「行数 + 内容指纹」判 skip → exit 0，stdout 有「已幂等补列」，无 `UndefinedColumn`；
2. `--fresh`：非空库**优雅拒绝**（文案是「非空/存在迁移元数据」，不是驱动异常）；
3. `--rollback --yes`：补列后正常清空并删元数据表（`metadata_table_present=false`）。

前红：同一用例在基线 worktree 上 `assert 1 == 0`（工具 exit 1，`minor_before.log` / `minor_before.xml`
由基线 `42e5b55` + 本卡测试文件跑出）。

## 3. PG 全量矩阵

命令（凭据只经 `secret/pg.env` 注入环境变量，未落盘）：

```bash
FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL="postgresql+psycopg://<user>:<password>@<host>:5432/<db>" \
  PYTHONPATH=$PWD <venv>/bin/python -m pytest -o addopts="" -m "not sqlite_only" \
  --junitxml=docs/evidence/v11_w4_3/postgres_matrix.xml
```

结果：**1413 passed / 8 skipped / 0 failed / 0 errors**（1421 collected，809.79s，`MATRIX_EXIT=0`；
JUnit `tests=1421 failures=0 errors=0 skipped=8`）。

8 个 skip 逐个交代：

| skip 原因 | 个数 | 处置 |
|---|---|---|
| `PG 升级/回滚链路需要 pg_dump/pg_restore`（c04/operation_idempotency/sec005/console_api） | 4 | 用 `FA_PG_DUMP_BIN`/`FA_PG_RESTORE_BIN` 指向 W3-4 证据里的 ssh→docker exec shim（本机无 PG 客户端）重跑：**18 passed** |
| `pg 客户端工具不可用（FileNotFoundError）`（`test_pg_backup`） | 2 | 同上（备份/恢复演练真实跑通） |
| `64 位平台上 c_long/c_ulong 读数一致`（`test_fs_guard`） | 1 | 既有平台边界，历轮矩阵一致 skip |
| `cache/docs/contracts/openapi.json 不存在`（`test_openapi_contract_sync` 的参数化副本） | 1 | 仓库内副本用例已跑并通过；cache 副本属宿主环境残留 |

即：**没有任何一条 skip 是因本卡改动引入**；能补跑的 6 条已补跑并全绿。


## 4. 文档可跑性验证

`scripts/probe_w4_3_docs_compose.py`（`docs_compose_probe.json`，exit 0）：

- compose：PyYAML 严格解析通过；12 项断言全 true（postgres 服务/镜像/本地卷/initdb 挂载/不发布端口/
  `pg_isready`/console DSN 为 `postgresql+psycopg`/DSN 指向 `postgres:5432`/console 无 sqlite/依赖
  `postgres: service_healthy`/`postgres-data` 声明/`synchronous_commit=on`）；
- 必填项 fail-closed：`FA_MASTER_KEY`、`FA_PG_PASSWORD`、`FA_NODE_ACTION_TOKEN`、
  `FA_RUNTIME_INTERNAL_TOKEN` **逐个**置空都会让插值报错（不会起来一个空口令栈）；
- 文档引用的脚本路径全部存在（`deploy/entrypoint-console.sh`、`deploy/postgres/initdb/01_extensions.sql`、
  `scripts/{migrate_and_bootstrap,migrate_sqlite_to_pg,backup_restore_drill,export_openapi}.py`）；
- 迁移工具 flag 全部在 `--help` 里（19 个），文档未出现工具不认识的 flag；
- 「SQLite 默认部署」表述 0 处。

## 5. 凭据零泄漏

`scripts/scan_credentials_w4_3.py` → `leak_scan_w4_3.json`：

- 真实口令值（`PG_OWNER_PASSWORD`/`PG_APP_PASSWORD`/`PG_BACKUP_PASSWORD`）逐字节扫描本卡改动的全部文件；
- 明文 DSN 正则（`postgresql+psycopg://user:<8+ 位非占位符>@`）扫描；
- 结果：41 个文件，**0 命中**；文档示例一律 `<password>` / `<PG_APP_PASSWORD>` 占位符。
- 过程留痕：首轮扫描在基线 pytest 日志（`minor_before.log/.xml`，断言 repr 回显了目标 URL）里
  命中真实口令 → 已用 `scripts/redact_evidence.py` 就地脱敏为 `***` 并复扫通过（这也说明扫描器
  真的按「真实值」比对，而不是只做正则猜测）。

## 6. 已知偏差 / 后续

1. **设计 §8 要求「迁移执行用 `pg_advisory_lock` 保证单迁移者」，实现里没有**：
   `scripts/migrate_and_bootstrap.py` 直接 `alembic upgrade head`，没有迁移锁（`pg_advisory_xact_lock`
   只在运行期临界区用）。本卡文档按**代码事实**写（单迁移者靠 entrypoint 串行 + 单实例），
   并在 feat log 登记为待裁决项（需另开卡：给迁移加上 advisory lock 或改设计口径）。

   > **2026-11-25 更新（`t_1dbcf6b4` / W4-3b）**：裁决 = 选项 1「补实现」，迁移入口已补会话级
   > `pg_advisory_lock` + 迁移前预检，并发启动安全（见 `02_console.md` §5）。本段保留为 W4-3
   > 当时的事实记录。
2. `deploy/Dockerfile.console` 新增的 PGDG 客户端安装需要构建机能访问 `apt.postgresql.org`；
   完全离线构建沿用 `01_prerequisites.md` §4 的增量镜像法（把客户端装进基座）。
3. compose/镜像在本机未实跑（见文首环境限制）。
