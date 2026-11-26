# W4-3 工程日志 · 部署/运维文档 PG 化 + compose 拓扑 + 残留 MINOR

- 任务卡：`t_1327417c`；分支 `v1.1/w4-3`（基线 `main@42e5b55`，未 push、未改 `main`）
- commit：`a5bc9c3`（MINOR + 用例）、`5f7ead7`（compose/文档）、证据 commit（本文件所在）
- 证据包：`docs/evidence/v11_w4_3/README.md`

## 1. 范围一：compose / Dockerfile PG 拓扑（W4-6 登记残留）

| 文件 | 变更 | 理由 |
|---|---|---|
| `deploy/docker-compose.yml` | 新增 `postgres` 服务：`pgvector/pgvector:pg16`、`postgres-data` 命名卷（本地盘）、`./postgres/initdb` 只读挂载、`pg_isready` healthcheck、`expose 5432` 不发布宿主、`-c synchronous_commit=on -c max_connections=100`、口令 `${FA_PG_PASSWORD:?}`；console 的 `FA_DATABASE_URL` 改为 `postgresql+psycopg://${FA_PG_USER}:${FA_PG_PASSWORD}@postgres:5432/${FA_PG_DB}`，`depends_on: postgres(service_healthy)`；`FA_ALLOW_INSECURE_PG` 默认 1（compose 内网明文，注释写明生产必须 TLS+置 0）；`console-data` 卷降级为「只放备份产物」 | v1.1 唯一引擎是 PG；旧 compose 的 `sqlite:////data/flash_agent_console.db` 会让「按 compose 起来」跑在已退役引擎上（entrypoint 现在会 exit 2，等于开发拓扑直接不可启动） |
| `deploy/postgres/initdb/01_extensions.sql` | 只建 `vector` 扩展 | Console 启动预检 `REQUIRED_EXTENSIONS=('vector',)` fail-closed；initdb 只在空卷首启执行，故只放「建库必需」 |
| `deploy/Dockerfile.console` | **删除** `FA_DATABASE_URL=sqlite://...` 默认值；新增 PGDG `postgresql-client-16`（`ARG PG_MAJOR=16`） | ① 默认值会让「忘了注入」变成悄悄跑 SQLite；② 在线备份/恢复在 Console 进程内直接 `pg_dump`/`pg_restore`（`console/db/backup.py`），基座自带客户端可能是 15，对 16 服务端会 `server version mismatch` |
| `deploy/.env.example` | 增 `FA_PG_USER/FA_PG_DB/FA_PG_PASSWORD/FA_PG_IMAGE/FA_ALLOW_INSECURE_PG` 与 DSN 覆盖说明；删已随写闸消失的 `FA_WRITE_GATE_TIMEOUT_MS` | 文档/模板与代码对齐（写闸参数已从代码删除，留着会误导运维去调一个不存在的旋钮） |

**验证口径（如实）**：本机无 `docker compose` 子命令、拉不到 `python:3.13-slim`/`pgvector` 镜像，
故 **compose 未实跑、镜像未 build**。改用静态探针 `scripts/probe_w4_3_docs_compose.py`：
PyYAML 严格解析（重复 key 报错）+ 手写 `${VAR}/${VAR:-d}/${VAR:?}` 插值子集 + 12 项拓扑断言 +
引用宿主路径存在性；结果 `issues: []`（`docs_compose_probe.json`）。其中「4 个 `${VAR:?}` 必填项
逐个置空都报错」是逐个验证的，不是只撞到第一个。

## 2. 范围二：部署/运维文档 PG 化

| 文档 | 主要变更 |
|---|---|
| `docs/deployment/02_console.md` | 概览改 PG 单引擎；§1.1 镜像特征（无默认 URL、含 pg_dump16）；§1.2 启动链（方言校验 → upgrade head → 引导 → uvicorn + lifespan 预检）；§2.2 存储表改 PG（`FA_DATABASE_URL` 无默认、`FA_PG_*`/`FA_DB_POOL_*` 真实变量名）；§2.6/§2.7 删除写闸参数；**§4 整节重写**为 PG 服务与持久卷（服务/卷/initdb/口令/网络/备份分卷）；§4.1 把 fsguard 与 2026-11-21 NFS 事故压成「历史包袱」并标明 v1.0 已退役；§5 迁移（单迁移者口径按代码事实写）；§6 `/ready` 字段以实现为准；§5.4 新增存量迁移指引 |
| `docs/deployment/08_operations.md` | §1 备份/校验/恢复/演练全部改 pg_dump/pg_restore（含 `--dialect postgres --pg-url` 真实用法）；§2.5 升级前检查改 PG 预检，「三件套拷贝」删除；§5 磁盘满改 53100→507 语义；新增 §8 连接数与容量（池参数/长事务/膨胀） |
| `docs/deployment/09_troubleshooting.md` | §2 新增 **SQLSTATE → HTTP 对照表**（507/503/重试全量）、启动预检失败 5 类、client/server version mismatch、认证/权限、连接数耗尽、锁与死锁；旧 SQLite 条目压成 1 条「v1.0 遗留库」提示 |
| `docs/deployment/10_security_checklist.md` | §F 重写为 PG 口径（数据卷本地盘/TLS/最小权限/备份恢复可用性/口令零明文/pg_hba/vector 来源）；§B/§D/§G 与一页速查同步 |
| `docs/deployment/01_prerequisites.md` | 新增 §3「PostgreSQL 16 + pgvector」前置（版本/扩展/客户端大版本/TLS/账号/本地盘），后续章节顺延；镜像章节补 PGDG 客户端 |
| `docs/deployment/00_overview.md`、`docs/deployment/README.md`、`README.md` | 拓扑/端口(5432 仅内网)/存储布局/索引/快速开始/本地开发示例改 PG；新增 11 章索引 |
| **`docs/deployment/11_sqlite_to_pg_migration.md`（新增）** | 存量迁移唯一运维口径：WAL checkpoint 前置（`-wal` 有未 checkpoint 帧 → 所有模式 fail-closed）、`--upgrade-source` 冻结链升级副本、`--dry-run`/正式迁移/`--verify-only`、`--rollback --yes` 三道护栏（缺 `--yes` exit 2 / 元数据+head 守卫 / `--force-rollback` 留痕）、resume 指纹口径（行数+内容指纹+source_head）、退出码 0/1/2/3、失败对照表 |
| `docs/deployment/postgres_docker_guide.md`（仓库外，项目文档目录） | 补 Console 接入口径（方言/账号分工/启动预检 5 项）、备份校验与 pg_restore 演练、§11 存量导入章节；章节号顺延 |

一致性自检：`grep` 全量扫描后「SQLite 默认部署」表述 **0 处**；残留 SQLite 提法均为「v1.0 历史 /
导入源 / 退役说明」，且都带标注。文档引用的 7 个脚本路径都存在，迁移工具 19 个 flag 都在 `--help` 里。

## 3. 范围三：W4-1h R1 MINOR（旧版 `_migrate_run` 无 `source_head`）

- 基线 `42e5b55`：旧工具建的 `_migrate_run` 只有 4 列；`metadata_tables()` 的 `SELECT ... source_head`
  直接抛 `UndefinedColumn`，`record_meta()` 在同一事务里接着 `InFailedSqlTransaction`（真实 PG 探针
  `legacy_meta_before.txt`）。`--resume`/`--verify-only`/`--rollback` 三条命令都会撞上。
- 修复：新增 `METADATA_SOURCE_HEAD_COLUMN` 与 `PgTarget.metadata_columns()` /
  `ensure_metadata_source_head_column()` / `_metadata_ready()`：
  - `metadata_tables()`、`ensure_metadata_table()`、`record_meta()` 三个入口惰性自举
    `ALTER TABLE "_migrate_run" ADD COLUMN IF NOT EXISTS source_head text`（可空列、不改已有行、每条命令最多内省一次）；
  - 补不上（无 DDL 权限等）→ 收敛成带处置命令的 `MigrationError`（仍 fail-closed，但不泄漏驱动栈）；
  - 语义保持：旧行 `source_head` 为 NULL → resume 判定里 `None` 视为「无 head 约束」，仍要比对行数+内容指纹。
- 用例 `test_legacy_metadata_table_self_heals_source_head`：`--resume`（补列 + 全表 skip + verify 绿）、
  `--fresh`（非空优雅拒绝，文案无 `source_head`/驱动异常）、`--rollback --yes`（清空并删元数据表）。
  前红后绿：基线 1 failed → 本卡 1 passed；`tests/test_migrate_sqlite_to_pg.py` 全量 **25 passed**。

## 4. 数字汇总

| 项 | 数字 |
|---|---|
| 本卡代码改动 | `scripts/migrate_sqlite_to_pg.py` +1 常量/4 方法（+66 行）、`tests/test_migrate_sqlite_to_pg.py` +1 用例（+66 行） |
| compose/文档 | 18 个文件、+1944/−519 行（`git show --stat 5f7ead7`） |
| PG 全量矩阵 | 1413 passed / 8 skipped / 0 failed（1421 collected，809.79s）；6 条环境 skip 补跑 18 passed |
| 迁移工具用例 | 25 passed |
| 文档/compose 探针 | exit 0，`issues: []`（12 项 compose 断言全 true、4 必填项 fail-closed、0 处 SQLite 默认表述） |
| 凭据扫描 | 30 个文件、0 命中 |
| 产品面 | `console/`、`runtime/`、`node/`、`shared/` **零改动**（本卡 diff 仅 `scripts/`、`tests/`、`deploy/`、`docs/`、`README.md`） |

## 5. 偏差与后续（需裁决）

1. **设计 §8 的「迁移执行用 `pg_advisory_lock` 保证单迁移者」未实现**：`scripts/migrate_and_bootstrap.py`
   没有迁移锁，`pg_advisory_xact_lock` 只在运行期临界区使用。本卡文档按代码事实写，并在 02 章 §5
   明确「不要并发起多个迁移进程」。建议另开卡二选一：给迁移加 advisory lock，或修订设计口径。

   > **2026-11-25 更新（`t_1dbcf6b4` / W4-3b，裁决 `t_950891c8` = 选项 1「补实现」）**：迁移入口
   > 已补会话级 `pg_advisory_lock` + 迁移前预检，`02_console.md` §5 的「不要并发」临时护栏已改为
   > 「并发启动安全」口径。本节保留为 W4-3 当时的事实记录，不再是现行口径。
2. **Dockerfile 的 PGDG 客户端安装需要构建机访问 `apt.postgresql.org`**；离线构建沿用
   `01_prerequisites.md` §4 的增量镜像法（把客户端装进基座）。本机无法 pull 基础镜像，未做 build 验证。
3. compose 未实跑（无 compose 子命令 + 无镜像），已用静态探针替代并在证据里显式声明限制。
