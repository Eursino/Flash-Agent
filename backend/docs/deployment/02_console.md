# 02 · Console 部署

Console 是整个系统的单点：管理面 API / PostgreSQL 客户端 / WSS 控制面 / 审计与备份都在这里。

- 数据库唯一引擎是 **PostgreSQL**（v1.1 起 SQLite 已退役）：`FA_DATABASE_URL` 只接受 `postgresql` 方言，缺失或非法即 fail-closed 拒绝启动
- 仍然建议**单实例部署**（不要水平扩容）：PG 本身允许多写者，但迁移入口、WSS 控制面与定时任务都是按单进程设计的
- PostgreSQL 服务与数据卷必须落在本地持久盘（禁止 NFS/SMB，见 §4）
- 主密钥必须由部署方从容器外注入（SEC-004）

---

## 1. 构建镜像

### 1.1 标准构建（默认国内加速镜像，可覆盖回 Docker Hub）

```bash
cd <仓库根目录>        # 含 deploy/ 与 console/ 的那一层
docker build -f deploy/Dockerfile.console -t flash-agent-console:0.1.0 .
```

镜像特征（来自 `deploy/Dockerfile.console`）：

| 项 | 值 |
|---|---|
| 基础镜像 | `dockerproxy.net/library/python:3.13-slim`（`BASE_IMAGE` 可覆盖） |
| 用户 | `flashagent`（uid/gid **10001**，非 root） |
| 工作目录 | `/app` |
| 预建目录 | `/data`（只放备份产物，`FA_BACKUP_DIR=/data/backups`）、`/workspace/backups` |
| 数据库客户端 | `pg_dump` / `pg_restore` **16**（PGDG `postgresql-client-16`，构建参数 `--build-arg PG_MAJOR` 可换大版本）；在线备份/恢复在 Console 进程内直接调用（`console/db/backup.py`），客户端必须与服务端同大版本 |
| 默认环境 | `FA_ENV=development`、`FA_BACKUP_DIR=/data/backups`；**`FA_DATABASE_URL` 无默认值**，必须由部署方注入 PG DSN（镜像内不再有 SQLite URL） |
| 监听 | `uvicorn console.main:app --host 0.0.0.0 --port 8000 --proxy-headers` |
| 健康检查 | `GET /health` |

Console 镜像同时被 Mock LLM / Mock MCP 复用（只换 `command`）。
Docker Hub 不可达时的替代构建方式与 ARG 覆盖表见 `01_prerequisites.md` §5。

### 1.2 启动方式（compose）

```bash
cd <仓库根目录>
cp deploy/.env.example deploy/.env          # 见 §3 填写
docker-compose -f deploy/docker-compose.yml up -d
docker-compose -f deploy/docker-compose.yml ps
```

Console 容器的入口脚本是 `deploy/entrypoint-console.sh`。compose 里 `console` 依赖 `postgres` 的 `condition: service_healthy`（`pg_isready` 通过才会起 Console），起来之后：

0. **校验 DSN 方言**：`FA_DATABASE_URL` 为空 / 空串 / `sqlite*` / 非法 scheme 一律 `exit 2`，中文文案且不回显 URL 内容；非 `postgresql` 时提示存量库用 `scripts/migrate_sqlite_to_pg.py` 导入（v1.1 唯一受支持后端是 PostgreSQL）
1. `python scripts/migrate_and_bootstrap.py --database-url "$FA_DATABASE_URL" --admin-username … --admin-password …`：`alembic upgrade head` + 幂等引导角色/管理员
2. `exec uvicorn console.main:app ...` 启动 API

**PG 启动预检在 uvicorn lifespan**（`console/db/dialect/postgres.py::PostgresProfile.verify_startup`，实例 `POSTGRES_PROFILE`，由 `console/main.py` 调用）——校验连通性、`server_version_num >= FA_PG_MIN_SERVER_VERSION`（默认 15）、必需扩展 `vector`（`FA_PG_REQUIRED_EXTENSIONS`）、alembic head 已就绪（`FA_PG_ALLOW_MIGRATIONS_PENDING` 可放宽）、`pg_is_in_recovery()=false`（非只读副本）、`synchronous_commit=on`、非 localhost 必须 `sslmode=require|verify-ca|verify-full`（`FA_ALLOW_INSECURE_PG=1` 仅测试逃生阀，会打 WARNING）。任一不过抛 `PostgresStartupError` → 容器退出（fail-closed，不会半死不活）。

**迁移失败则容器直接退出**，不会带着半迁移的库对外服务。

> 迁移串行口径：迁移工具用**会话级** `pg_advisory_lock`（固定 key，独立 autocommit 连接，覆盖 `alembic upgrade head` + 引导全程，`finally` 释放）保证**单迁移者**，因此并发启动安全——后到者等待锁，取到锁后若已在 head 则跳过 `upgrade`、直接做幂等引导，两个进程都 `exit 0`。取锁**之前**先做 `SELECT 1` + 版本 + 必需扩展预检（失败 `exit 2`，不回显 URL）。运行期的 `pg_advisory_xact_lock(hashtext(...))` 是另一套事务级临界区锁，与迁移锁 key 空间不重叠（见 `scripts/migrate_and_bootstrap.py` 的 `MIGRATION_LOCK_KEY` 碰撞分析）。

示意启动日志（字段与文案取自 `entrypoint-console.sh`、`scripts/migrate_and_bootstrap.py`、`postgres.py` 的日志格式；revision 名取自 `console/migrations/versions/`。版本号/表数随环境不同，这不是一次真实运行的抓取）：

```
[entrypoint] 执行数据库迁移（PostgreSQL 连通性/版本/扩展/TLS 由迁移脚本与启动期 profile 承担）...
[migrate] 开始获取迁移锁 pg_advisory_lock(5062412433265672532)（会话级、独立连接；最长等待 900s）
[migrate] 已取得迁移锁 pg_advisory_lock(5062412433265672532)（会话级，独立连接）
[migrate] 执行 alembic upgrade head（current=None）
INFO  [alembic.runtime.migration] Running upgrade  -> 0001_initial
INFO  [alembic.runtime.migration] Running upgrade 0001_initial -> 0002_user_sessions
INFO  [alembic.runtime.migration] Running upgrade 0002_user_sessions -> 0003_control_plane
...
INFO  [alembic.runtime.migration] Running upgrade 0013_config_skill_ack -> 0014_backup_metadata
[migrate] 已释放迁移锁 pg_advisory_unlock(5062412433265672532)
迁移完成：roles_created=6 admin_created=True admin=admin
[entrypoint] 启动 Console API...
INFO  postgres startup check ok database=flashagent server=16.x extensions=['vector'] alembic_head=0014_backup_metadata in_recovery=False ssl=on tls_policy=local tables=...；写闸关闭，多写者由数据库保证
INFO:     Application startup complete.
```

库已经在 head 时 Alembic 不打印任何 `Running upgrade`，日志是 `[migrate] alembic current=<head> 已在目标 <head>：跳过 upgrade（幂等…）` → `迁移完成…` → `postgres startup check ok`；并发启动时后到者就是这条路径（等锁 → 确认 head → 幂等引导）。

---

## 2. 环境变量完整清单

「必填」= 缺失会导致启动失败或功能不可用（含安全上不可接受）。

### 2.1 基础

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_ENV` | 建议 | `development` | `production`/`prod` 会触发**安全强校验**：拒绝 `dev-only`/`insecure` 的会话密钥、要求 `FA_COOKIE_SECURE=true`，并关闭 `/docs`、`/redoc`、`/openapi.json` |
| `FA_LOG_LEVEL` | 否 | `INFO` | 日志级别 |
| `FA_MAX_REQUEST_BODY_BYTES` | 否 | `1048576` | 单请求体上限（1 MiB） |

### 2.2 存储（PostgreSQL）

v1.1 唯一受支持后端是 **PostgreSQL + psycopg**（`requirements.txt`：`psycopg[binary]>=3.2`）。下表变量名与默认值均取自 `console/config.py`、`console/db/dialect/postgres.py`、`console/db/storage.py`、`console/db/backup.py`。

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_DATABASE_URL` | **是** | **无默认值**（缺失/空串即启动失败） | 形如 `postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require`。驱动必须显式写 `+psycopg`；非 localhost 必须带 `sslmode=require/verify-ca/verify-full`。空串、`sqlite*`、其它 scheme 由 entrypoint `exit 2`（`console/config.py` 对非 postgresql 方言抛 `ConfigValidationError`） |
| `FA_BACKUP_DIR` | 建议 | `./var/backups`（镜像内 `FA_BACKUP_DIR=/data/backups`） | **备份产物**目录（`pg_dump --format=custom` 落盘处），与 PG 数据卷分离；可放网络盘/对象存储同步（见 08 章） |
| `FA_ALLOW_INSECURE_PG` | 否 | 未设置（= 不允许） | 非 localhost 且 DSN 无安全 `sslmode` 时的**测试逃生阀**：置 `1` 才放行并打 WARNING。生产必须不设或 `0`（compose 开发拓扑默认 `1`，见 §4） |
| `FA_PG_MIN_SERVER_VERSION` | 否 | `15` | 启动预检要求的最低 PG 主版本（`server_version_num` 低于即拒绝启动） |
| `FA_PG_REQUIRED_EXTENSIONS` | 否 | `vector` | 逗号分隔的必需扩展；缺失即 fail-closed。compose 的 `deploy/postgres/initdb/01_extensions.sql` 建 `vector` |
| `FA_PG_ALLOW_MIGRATIONS_PENDING` | 否 | 未设置（= 不放行） | 迁移未到 alembic head 时是否仍放行启动；只给迁移工具/演练用，正常部署不要开 |
| `FA_DB_POOL_SIZE` / `FA_DB_MAX_OVERFLOW` / `FA_DB_POOL_TIMEOUT` | 否 | `16` / `24` / `30` | 连接池大小 / 溢出 / 取连接超时（秒）。**前缀是 `FA_DB_`，不是 `FA_PG_`** |
| `FA_PG_CONNECT_TIMEOUT` / `FA_PG_STATEMENT_TIMEOUT_MS` / `FA_PG_IDLE_TX_TIMEOUT_MS` / `FA_PG_LOCK_TIMEOUT_MS` | 否 | `10` / `30000` / `60000` / `10000` | 连接超时（秒）与语句/空闲事务/锁超时（毫秒）；超时按 503 结束请求，不把线程挂死 |
| `FA_PG_BLOAT_WARN_RATIO` | 否 | `0.2` | 表膨胀（死元组占比）告警阈值，只进 `/ready` 的 `storage` 块，不阻断写入 |
| `FA_PG_DUMP_BIN` / `FA_PG_RESTORE_BIN` / `FA_PG_BACKUP_TIMEOUT_SECONDS` | 否 | `pg_dump` / `pg_restore` / `900` | 备份/恢复可执行文件（可带 `ssh … docker exec …` 前缀）与子进程超时 |
| `FA_MIN_FREE_DISK_BYTES` | 否 | `52428800`（50 MiB） | PG 下**仅为告警/就绪阈值**：`/ready` 的 `storage.min_free_bytes` / `storage.low_space` 用它；**不再写前阻断**（PG 的 `capacity()` 恒 `writable=true`，真实磁盘满由服务端 `53100`/`53200` → HTTP **507** 兜底） |
| `FA_MIN_FREE_DISK_MB` | 否 | `50` | `console/db/storage.py` 的 MB 口径阈值来源（同样只用于告警线） |
| `FA_STORAGE_GUARD_ENABLED` | 否 | `true` | 写前空间预检开关。PG 的 `local_file_path()` 返回 `None`，该预检对 PG **不生效**（保留给 `/ready` 的 `storage.guard_enabled` 字段） |
| `FA_DB_FS_GUARD_ENABLED` | 否 | `true` | **仅 SQLite 时代有意义**（网络盘拒绝启动）。v1.1 的 PG profile 显式忽略该参数（`verify_startup(fs_guard_enabled=…)` 标注为 noqa），PG 部署的等价保护见 §1.2 的启动预检 |

### 2.3 会话 / Cookie / CSRF

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_SESSION_SECRET` | **是** | `dev-only-insecure-secret-change-me` | 会话签名密钥，**≥ 32 字符**（更短直接启动失败）；生产禁止含 `dev-only`/`insecure` |
| `FA_SESSION_TTL_SECONDS` | 否 | `28800`（8h） | 会话有效期 |
| `FA_COOKIE_SECURE` | 生产**是** | `false` | TLS 环境必须 `true` |
| `FA_COOKIE_DOMAIN` | 否 | 空 | 同源部署留空；跨子域时填写 |
| `FA_SESSION_COOKIE_NAME` | 否 | `fa_session` | 会话 Cookie 名（HttpOnly） |
| `FA_CSRF_COOKIE_NAME` | 否 | `fa_csrf` | CSRF 双提交 Cookie 名（**非** HttpOnly，前端要读） |
| `FA_CSRF_HEADER_NAME` | 否 | `X-CSRF-Token` | 写请求必须携带的 CSRF 头 |
| `FA_SESSION_TOUCH_INTERVAL_SECONDS` | 否 | `60` | 会话活跃时间节流写（0 = 每请求都写，不推荐） |
| `FA_ALLOWED_ORIGINS` | **是** | `http://localhost:5173,http://localhost:8000` | 允许的前端 Origin（逗号分隔）。**写请求的 Origin 校验**与 CORS 都用它。compose 部署下由 `deploy/.env` 的 `FA_ALLOWED_ORIGINS` 驱动（`${FA_ALLOWED_ORIGINS:-…}`，见 deploy/.env.example）；默认值只覆盖本地开发，用 IP/域名访问时必须写实际访问源，否则写操作 403 `ORIGIN_NOT_ALLOWED` |
| `FA_LOGIN_RATE_LIMIT_WINDOW` | 否 | `300` | 登录失败计数窗口（秒） |
| `FA_LOGIN_RATE_LIMIT_MAX` | 否 | `5` | 窗口内最大失败次数，超出返回 `429 RATE_LIMITED` |

### 2.4 引导 / 主密钥

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_BOOTSTRAP_ADMIN_USERNAME` | 建议 | 空 | 首次引导的管理员名（compose 默认 `admin`） |
| `FA_BOOTSTRAP_ADMIN_PASSWORD` | 首次**是** | 空 | 首次引导口令；**引导成功后请从环境移除** |
| `FA_MASTER_KEY` | **是** | 空 | 密钥加密主密钥，**≥ 32 字符**（或 32 字节 base64）。由部署方注入，禁止写入数据库/备份/仓库；缺失时 `/secrets` 相关接口返回 `503 SECRET_BACKEND_UNAVAILABLE` |
| `FA_MASTER_KEY_VERSION` | 否 | `1` | 当前主密钥版本号 |
| `FA_MASTER_KEY_PREVIOUS` | 否 | 空 | 轮换期间的上一版主密钥（解密旧数据用） |
| `FA_MASTER_KEY_PREVIOUS_VERSION` | 否 | 空 | 必须 **> 0 且 < 当前版本号**，否则启动即报错 |

### 2.5 控制通道 / 遥测

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_CONTROL_ENABLED` | 否 | `true` | WSS 控制面总开关 |
| `FA_CONTROL_HEARTBEAT_INTERVAL_SECONDS` | 否 | `15` | 心跳（必须 > 0） |
| `FA_CONTROL_OFFLINE_THRESHOLD_SECONDS` | 否 | `45` | 离线判定阈值（必须 > 0）；建议 ≥ 3 × 心跳 |
| `FA_CONTROL_TICK_INTERVAL_SECONDS` | 否 | `0.5` | 控制面调度 tick |
| `FA_CONTROL_COMMAND_TTL_SECONDS` | 否 | `60` | 命令 TTL（过期不再下发） |
| `FA_CONTROL_MESSAGE_RETENTION_SECONDS` | 否 | `3600` | 控制消息去重/幂等记录保留时长 |
| `FA_CONTROL_MAX_ATTEMPTS` | 否 | `2` | 单命令最大尝试次数 |
| `FA_METRICS_BUCKET_SECONDS` | 否 | `60` | 遥测聚合粒度 |
| `FA_METRICS_RETENTION_DAYS` | 否 | `30` | 指标保留天数 |

### 2.6 开发期模型默认值（Console 侧）

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_PROVIDER_BASE_URL` | 否 | `http://mock-llm:8090/v1` | 仅开发默认值；真实模型请用配置中心（07 章） |
| `FA_PROVIDER_MODEL` | 否 | `mock-small` | 同上 |
| `FA_PROVIDER_API_KEY` | 否 | 空 | **不要**用它配真实密钥；真实密钥用 SecretRef（07 章） |
| `FA_PROVIDER_DISCOVERY_TIMEOUT_MS` | 否 | `5000` | CR-003 模型发现代理的默认上游超时（毫秒，1000~600000），请求体 `timeout_ms` 可覆盖 |
| `FA_RUNNER_ENGINE` | 否 | `flash` | 引擎维度：`flash` / `native`。**不是**执行 mode（`runner.mode` ∈ `direct`/`fast_tool`/`complex`）；旧名 `FA_RUNNER_MODE` 已废弃 |

### 2.7 诊断（一般不需要改）

| 变量 | 默认 | 说明 |
|---|---|---|
| `FA_TOUCH_GATE_TIMEOUT` | `0.2` | 会话活跃时间写的非阻塞等待上限（秒，`console/api/middleware.py`） |
| `FA_BUILD_REVISION` | 空 | 构建时注入的 commit 号；`/ready` 的 `build_revision` 原样回显，便于对账「跑的是哪个 commit」 |

> v1.0 SQLite 时代的进程内写闸参数（`FA_WRITE_GATE_TIMEOUT_MS`、`FA_GATE_SLOW_WARN`、
> `FA_DB_GATE_DEBUG`）与 `FLASH_AGENT_DB_TRACE` 已随写闸一起删除，PG 下设置它们不会有任何效果 ——
> PG 的并发由 MVCC + 行锁 + **事务级** advisory lock 承担（`pg_advisory_xact_lock`，仅运行期
> 临界区使用；迁移串行口径见 §5）。

---

## 3. 主密钥外部注入（SEC-004）

原则：**主密钥只存在容器外的环境变量/密钥管理里**，不落库、不进备份、不进镜像、不进 compose 文件。

### 3.1 推荐：从文件读入环境（避免出现在 `docker inspect` 的明文里）

```bash
# 一次性生成（root only）
sudo sh -c 'openssl rand -base64 48 > /opt/flash-agent/secrets/master.key'
sudo sh -c 'openssl rand -hex 32 > /opt/flash-agent/secrets/session.secret'
sudo chmod 600 /opt/flash-agent/secrets/*.key /opt/flash-agent/secrets/*.secret
```

启动时注入：

```bash
export FA_MASTER_KEY="$(sudo cat /opt/flash-agent/secrets/master.key)"
export FA_SESSION_SECRET="$(sudo cat /opt/flash-agent/secrets/session.secret)"
docker-compose -f deploy/docker-compose.yml up -d
```

### 3.2 compose 已内置的强制检查

`deploy/docker-compose.yml` 对主密钥用的是 `${FA_MASTER_KEY:?必须设置 FA_MASTER_KEY}`：
**变量为空时 compose 直接报错退出**，不会启动一个"密钥功能静默降级"的 Console。

```bash
$ docker-compose -f deploy/docker-compose.yml up -d
... 必须设置 FA_MASTER_KEY（见 .env.example）
```

### 3.3 轮换流程

```bash
# 当前 v1 → 新 v2
export FA_MASTER_KEY_PREVIOUS="$FA_MASTER_KEY_V1"
export FA_MASTER_KEY_PREVIOUS_VERSION=1
export FA_MASTER_KEY="$FA_MASTER_KEY_V2"
export FA_MASTER_KEY_VERSION=2
# 重启 Console，然后调用 rekey 把旧密文全部迁到 v2
curl -X POST http://console/api/v1/secrets:rekey -H "X-CSRF-Token: $CSRF" -H "Origin: $ORIGIN"
```

> 校验规则（代码强制）：`FA_MASTER_KEY_PREVIOUS_VERSION` 必须 > 0 且 **严格小于** 当前版本号。
> 违反会让 `current_key()` 选错密钥去加密新数据，因此直接拒绝启动。

---

## 4. PostgreSQL 服务与持久卷

compose 片段（取自 `deploy/docker-compose.yml`，省略无关字段）：

```yaml
services:
  postgres:
    image: ${FA_PG_IMAGE:-dockerproxy.net/pgvector/pgvector:pg16}
    environment:
      POSTGRES_USER: ${FA_PG_USER:-flashagent}
      POSTGRES_PASSWORD: ${FA_PG_PASSWORD:?必须设置 FA_PG_PASSWORD（见 deploy/.env.example）}
      POSTGRES_DB: ${FA_PG_DB:-flashagent}
    command: ["postgres", "-c", "synchronous_commit=on", "-c", "max_connections=100"]
    volumes:
      - postgres-data:/var/lib/postgresql/data
      - ./postgres/initdb:/docker-entrypoint-initdb.d:ro
    expose:
      - "5432"            # 不发布到宿主：只有 compose 内网（console）能连
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U \"$${POSTGRES_USER}\" -d \"$${POSTGRES_DB}\" -h 127.0.0.1"]

  console:
    environment:
      # 由 FA_PG_* 拼出（compose 不支持嵌套插值）；生产必须带 sslmode=require
      FA_DATABASE_URL: postgresql+psycopg://${FA_PG_USER:-flashagent}:${FA_PG_PASSWORD:?必须设置 FA_PG_PASSWORD（见 deploy/.env.example）}@postgres:5432/${FA_PG_DB:-flashagent}
      FA_ALLOW_INSECURE_PG: ${FA_ALLOW_INSECURE_PG:-1}   # 开发内网明文；生产必须 0 并上 TLS
    volumes:
      - console-data:/data     # 只放备份产物，PG 数据在 postgres-data

volumes:
  postgres-data:              # PG 数据（必须本地盘）
  console-data:               # 备份产物
```

要点：

1. **服务**：`postgres` 默认用 `dockerproxy.net/pgvector/pgvector:pg16`（国内加速路径；PG 16 + `vector` 扩展，`FA_PG_IMAGE` 可覆盖）。升大版本时 Console 镜像里的 `pg_dump`/`pg_restore` 也要一起升（`docker build --build-arg PG_MAJOR=…`），否则在线备份会因 client/server version mismatch 失败。
2. **initdb 只建扩展**：`deploy/postgres/initdb/01_extensions.sql` 只有一句 `CREATE EXTENSION IF NOT EXISTS vector;`，且**只在数据卷首次初始化时**执行（`/docker-entrypoint-initdb.d` 语义）。改它不影响已有卷；部署到外部 PG（RDS/自建）必须手工建 `vector`，否则启动预检直接 fail-closed。
3. **持久卷**：`postgres-data` 必须是**本地盘**上的命名卷（或宿主本地目录）。**禁止放在 NFS/SMB/云盘多挂载**：PG 依赖本地的 `fsync`、文件锁与 WAL 语义，网络盘会导致数据损坏，不是「慢一点」的问题。
4. **口令注入**：`${FA_PG_PASSWORD:?…}` —— 值为空时 compose 直接报错退出，不会起来一个空口令的 PG。口令只出现在 `.env`/密钥管理里，示例一律用 `<password>`。
5. **网络**：`postgres` 只 `expose: 5432`，不发布宿主端口。需要本机 `psql` 时走容器：
   ```bash
   docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent
   ```
6. **备份产物**在 `console-data:/data`（`FA_BACKUP_DIR=/data/backups`），与 PG 数据卷分离，便于异地同步（`pg_dump --format=custom`，见 08 章）。备份产物可以放网络盘/对象存储；**只有数据卷不行**。

检查：

```bash
docker-compose -f deploy/docker-compose.yml ps       # postgres 应为 healthy，console 依赖它
docker exec flash-agent-postgres-1 pg_isready -U flashagent -d flashagent
docker volume inspect flash-agent_postgres-data
```

### 4.1 历史包袱：2026-11-21 网络盘事故与 fsguard（v1.0 SQLite 时代，v1.1 已退役 SQLite）

2026-11-21 在测试服务器部署 `6edca1ce` 时，Console 的 `/data` 实际落在 **NFS** 上：同一次写入在 NFS 上约 2.8s、本地盘约 0.3s，写事务在进程内写闸排队并击穿 6s 预算，日志出现 `write gate timeout`；随后 control plane tick 失败，`/ready` 不健康，L1~L4 全部超时。回滚到旧版 `0.1.0` 后同一 NFS 上跑 17h 零错误 —— 旧版没有写闸、写路径也更轻。

当时的结论与防护（**均为 SQLite 时代产物，v1.1 已全部退役**）：

- SQLite WAL 依赖本地文件锁，网络盘的延迟与锁语义不满足假设；
- 落地手段是 `fsguard`（`statfs(2)` 的 `f_type` 拒绝 NFS/SMB/FUSE/Ceph/Lustre…）加进程内写闸；
- v1.1 起 SQLite 退役：fsguard 仅对 SQLite 有意义，**不是 PG 部署步骤**（对 PG DSN 跑它只会 `exit 1`，那是工具的方言契约）；写闸代码与相关环境变量已删除。

对 PG 保留的只有那条硬约束本身，理由换成了 PG 的本地 `fsync`/文件锁/WAL 语义：**`postgres-data` 必须本地盘**（见上文要点 3）。存量 SQLite 库的导入见 §5.4 与 `11_sqlite_to_pg_migration.md`。

---

## 5. Alembic 迁移

迁移链（HEAD = `0014_backup_metadata`，共 14 个 revision；跑完 29 张业务表，`alembic_version` 另计）：

| revision | 内容 |
|---|---|
| `0001_initial` | 基线（25 张 `fa_` 表；v1.1 起只产出 PostgreSQL DDL） |
| `0002_user_sessions` | 会话表 `fa_user_sessions`（SEC-001） |
| `0003_control_plane` | 控制面：配置应用状态 + 控制消息去重表 |
| `0004_m3_resources` | 灰度发布记录表 + 审计追加保护 + 指标索引 |
| `0005_artifact_status` | Artifact 草稿/发布状态 |
| `0006_channel_runtime_scope` | Channel 的 Runtime 归属 |
| `0007_confirmations` | 高风险操作二次确认凭据（SEC-007） |
| `0008_runtime_tags` | Runtime 标签（CM-006） |
| `0009_runtime_tag_lower_index` | Runtime 标签大小写不敏感筛选的表达式索引 |
| `0010_config_apply_retry` | 配置应用重试计数 + 组件健康持久化 |
| `0011_canary_batches` | 灰度批次流水、批量粒度与幂等键（CFG-008） |
| `0012_skill_model` | Skill 资源独立化：六表数据面 |
| `0013_config_skill_ack` | 配置发布 privileged 技能确认（ack）列 |
| `0014_backup_metadata` | 备份元数据列 |

> 版本事实源是 PG 里的 `alembic_version` 表（PG 没有 `user_version`），`/ready` 的
> `database.alembic_head` 直接反映它。

### 5.1 正常路径

容器入口已自动执行（`alembic upgrade head` + 引导角色/管理员），无需手工操作。迁移是幂等的：
已在 head 时重跑不会做任何事。

迁移工具只有两个官方入口，二者等价：

- 容器入口：`deploy/entrypoint-console.sh` → `python scripts/migrate_and_bootstrap.py`
- 手工：`python scripts/migrate_and_bootstrap.py --database-url "$FA_DATABASE_URL"`

**单迁移者**：同一个库同一时刻只会有一个迁移进程——脚本用会话级 `pg_advisory_lock`（固定 key）包住 `upgrade head` + 引导全程，并发启动安全（等待者确认已在 head 后跳过 upgrade、直接幂等 bootstrap，两个进程都 `exit 0`）。
滚动升级/手工迁移撞车时不再需要人工串行：后到者等锁即可。仍建议把迁移耗时压在发布窗口内（等锁会让启动变慢）。
迁移前预检（`SELECT 1` + 版本 + 必需扩展）在取锁之前 fail-closed：库不可用时立刻 `exit 2`，不会留下半迁移 schema。

**等锁有上限、等待期有日志**（v1.1 W4-3c）：取锁前先打印一行
`[migrate] 开始获取迁移锁 pg_advisory_lock(5062412433265672532)（会话级、独立连接；最长等待 N s）`，
并给持锁连接设 `lock_timeout`。持锁者卡死时不再**静默 hang**：

- 等待超过 N 秒 → stderr `[migrate-lock] ERROR 等待迁移锁超时（Ns，当前持有者 pid=…）…` + `exit 2`
  （编排层重试即可；可用 `pg_stat_activity` 按 pid 排查持有者）；
- 上限默认 900s，用环境变量 `FA_MIGRATION_LOCK_TIMEOUT_SECONDS`（正整数，秒）调整；
  非法值 **fail-closed**（`exit 2`，不猜等待策略）。真实全量迁移耗时远小于默认值；
- 释放日志只在**确实持锁**且 `pg_advisory_unlock` 返回 `true` 时打印；返回 `false`
  （会话被服务端断开 / `pg_terminate_backend` / `idle_session_timeout`）改打
  `WARNING … 当前会话并未持有该锁`，不再谎报「已释放」。

### 5.2 手工执行（排障 / 单独跑迁移容器）

```bash
docker exec -it flash-agent-console-1 sh -c \
  'python scripts/migrate_and_bootstrap.py \
     --database-url "$FA_DATABASE_URL" \
     --admin-username "$FA_BOOTSTRAP_ADMIN_USERNAME" \
     --admin-password "$FA_BOOTSTRAP_ADMIN_PASSWORD"'
# 输出：迁移完成：roles_created=6 admin_created=True admin=admin
```

不带管理员口令时只迁移不建管理员：

```bash
docker exec -it flash-agent-console-1 sh -c \
  'python scripts/migrate_and_bootstrap.py --database-url "$FA_DATABASE_URL"'
# 警告：未提供管理员口令，仅执行迁移与角色初始化（stderr）
```

**变量必须在容器内展开**（v1.0 SQLite 时代就踩过的坑，PG 下完全一样）：`FA_DATABASE_URL` 只存在于
容器环境里。写成 `docker exec … --database-url "$FA_DATABASE_URL"` 而**没有** `sh -c` 时，是**宿主机**
shell 先展开 —— 宿主机通常没有这个变量，于是传入空串：

```bash
# ✅ 正确：交给容器内的 sh 展开
docker exec -it flash-agent-console-1 sh -c \
  'python scripts/migrate_and_bootstrap.py --database-url "$FA_DATABASE_URL"'

# ❌ 错误：宿主机先展开 → 空串 → migrate_and_bootstrap 以 exit 2 拒绝
docker exec -it flash-agent-console-1 \
  python scripts/migrate_and_bootstrap.py --database-url "$FA_DATABASE_URL"
```

空串/非法 scheme 现在由 `validate_database_url()` 直接 `exit 2` + 中文文案（`[db-url] ERROR …`），
不会落到 SQLAlchemy 的解析 traceback；文案同样不回显 URL 内容。

### 5.3 迁移与就绪的关系

`/ready` 检查表数量（下限判断：`table_count < EXPECTED_TABLES` 即 503），不足时返回
**503 `status=migrating`**，编排器据此不接流量。因此「容器起来了但 `/ready` 一直 503」通常就是
迁移没跑完/失败。启动期还有更强的一道闸：`verify_startup` 会比对 `alembic_version` 与脚本链 head，
不一致即 `PostgresStartupError`（容器直接退出），除非显式设了 `FA_PG_ALLOW_MIGRATIONS_PENDING`。

### 5.4 存量 SQLite 库迁移

v1.0 的 SQLite 库不能直接给 v1.1 用，需离线导入 PostgreSQL：

1. **先冻结源库**：停掉旧 Console，或对源库执行 `PRAGMA wal_checkpoint(TRUNCATE)`。`-wal` 里若有未 checkpoint 的帧，所有模式都 fail-closed 拒绝继续。
2. 存量 v1.0/v1.0.0-GA 源库先沿冻结链升级到副本（只写副本，原库只读）：`python scripts/migrate_sqlite_to_pg.py --source sqlite:////data/flash_agent_console.db --upgrade-source`（这里的 `sqlite://` 只是**旧库路径**，不是可用的部署配置）。
3. 再用 `--source <副本> --target "<PG DSN>"` 正式导入（支持 `--dry-run` / `--resume` / `--verify-only`）。
4. 校验通过后把 `FA_DATABASE_URL` 切到 PG，起 v1.1 Console。

完整步骤、字段映射与回退口径见 [`11_sqlite_to_pg_migration.md`](./11_sqlite_to_pg_migration.md)。

---

## 6. 健康检查端点

| 端点 | 用途 | 正常返回 |
|---|---|---|
| `GET /health` | 存活探针（compose/Dockerfile healthcheck 用它） | `200 {"status":"ok","version":"0.1.0"}` |
| `GET /ready` | 就绪探针（DB 连通、alembic head/表数、容量告警） | `200`，见下 |

`/ready` 的 `database` 块由 `console/db/dialect/postgres.py::health()` 产出，`storage` 块由 `capacity()` 产出。
下面是**字段形状示意**（字段名与语义取自 `console/api/routes/health.py` 与 `postgres.py`；数值是占位，不是真实抓取）：

```json
{
  "status": "ok",
  "version": "0.1.0",
  "build_revision": "6edca1ce",
  "database": {
    "journal_mode": null,
    "synchronous": null,
    "foreign_keys": null,
    "busy_timeout": null,
    "busy_timeout_role": null,
    "busy_timeout_expected": null,
    "write_gate_timeout_ms": null,
    "user_version": null,
    "table_count": 29,
    "storage_profile": "postgresql",
    "server_version": "16.x",
    "version_text": "PostgreSQL 16.x ...",
    "synchronous_commit": "on",
    "statement_timeout": "30s",
    "in_recovery": false,
    "database": "flashagent",
    "database_size": 123456789,
    "alembic_head": "0014_backup_metadata",
    "version_source": "alembic_version"
  },
  "storage": {
    "path": "postgresql:flashagent",
    "free_bytes": 53687091200,
    "min_free_bytes": 52428800,
    "writable": true,
    "database_bytes": 123456789,
    "low_space": false,
    "guard": "warning-only",
    "bloat": {
      "live_tuples": 84213,
      "dead_tuples": 1042,
      "reclaimable_bytes_estimate": 81920,
      "warn_ratio": 0.2
    },
    "bloat_warning": false,
    "dead_tuple_ratio": 0.0122,
    "top_bloat_tables": [],
    "guard_enabled": true
  }
}
```

`database` 块里为 `null` 的字段（`journal_mode` / `synchronous` / `foreign_keys` / `busy_timeout*` /
`write_gate_timeout_ms` / `user_version`）是 v1.0 SQLite 时代留下的**字段形状**，PG 下没有对应语义，
恒为 `null` —— 判断迁移是否到头看 `alembic_head`，不看 `user_version`。

`/ready` 的 `status` 取值：

| `status` | HTTP | 含义 | 处理 |
|---|---|---|---|
| `ok` | 200 | 数据库可达、表数量 ≥ 29 下限 | 正常 |
| `migrating` | 503 | `table_count < EXPECTED_TABLES`（迁移未完成） | 执行 §5.2 |
| `storage_full` | 503 | 文件级方言的「磁盘满」判定（`storage.writable=false` 且守卫生效） | **PG 下不可达**：PG 的 `capacity()` 恒 `writable=true`，真实磁盘满由服务端 `53100` → 507 兜底 |
| `unavailable` | 503 | 数据库不可用（只回异常类名，不泄露堆栈） | 看容器日志 |

> 表数量是**下限**判断（`table_count < EXPECTED_TABLES` 才 503），常量 `EXPECTED_TABLES = 29`
> （不含 `alembic_version`）。存量库在升级过渡期只迁到旧 revision 也不会被误判成 503，但
> 启动预检仍会因 head 不匹配拒绝启动（除非 `FA_PG_ALLOW_MIGRATIONS_PENDING=1`）。

---

## 7. TLS / 反向代理

Console 自身只监听 HTTP（8000），**TLS 在反向代理终止**。uvicorn 以 `--proxy-headers` 启动，
会信任 `X-Forwarded-*`。

生产必配：

```bash
FA_ENV=production
FA_COOKIE_SECURE=true                 # 否则启动即报错
FA_ALLOWED_ORIGINS=https://fa.example.com   # 必须是浏览器的真实 Origin，含协议
```

nginx 片段（与 03 章的前端配置合并即为一套）：

```nginx
server {
    listen 443 ssl http2;
    server_name fa.example.com;

    ssl_certificate     /etc/nginx/certs/fa.crt;
    ssl_certificate_key /etc/nginx/certs/fa.key;

    # 前端静态资源
    root /opt/flash-agent/frontend-dist;
    index index.html;
    location / { try_files $uri $uri/ /index.html; }

    # 管理面 API
    location /api/ {
        proxy_pass http://127.0.0.1:18000;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 2m;          # 略大于 FA_MAX_REQUEST_BODY_BYTES
    }
}
```

注意事项：

1. **Cookie 与 CSRF 依赖同源**：前端与 `/api` 必须在**同一个 Origin**（同域名同端口）。
   跨域部署会同时踩 CSRF 双提交 Cookie 的 `SameSite` 与 Origin 校验，不建议。
2. `FA_ALLOWED_ORIGINS` 必须写成浏览器的真实 Origin（`https://fa.example.com`），不要带尾斜杠。
3. 若反向代理改了路径前缀（如 `/console/api`），前端 `VITE_API_BASE_URL` 与后端路由都会对不上，禁止。
4. **数据库链路是另一条 TLS**：`FA_DATABASE_URL` 指向非 localhost 的 PG 时必须带 `sslmode=require|verify-ca|verify-full`，否则启动预检 fail-closed（`FA_ALLOW_INSECURE_PG=1` 只是测试逃生阀）。反向代理的证书与它无关。

---

## 8. 初始管理员安全创建

`scripts/migrate_and_bootstrap.py` 是幂等的：已存在同名管理员时不会重置口令。

推荐流程：

```bash
# 1) 生成一次性强口令（不要写进仓库/工单）
ADMIN_PW="$(openssl rand -base64 24)"

# 2) 首次启动时通过环境注入（compose 已支持；同时需要 FA_PG_PASSWORD 与 FA_MASTER_KEY，否则 compose 直接报错退出）
FA_BOOTSTRAP_ADMIN_USERNAME=admin FA_BOOTSTRAP_ADMIN_PASSWORD="$ADMIN_PW" \
  docker-compose -f deploy/docker-compose.yml up -d console

# 3) 确认引导结果
docker logs flash-agent-console-1 | grep 迁移完成
# 迁移完成：roles_created=6 admin_created=True admin=admin

# 4) 立刻把口令从环境里摘掉并重启（避免长期留在 docker inspect 中）
docker-compose -f deploy/docker-compose.yml up -d --force-recreate console
```

引导会自动创建 6 个角色：
`system_admin` / `runtime_admin` / `config_editor` / `tester` / `auditor` / `viewer`，
并把管理员绑到 `system_admin`（global scope）。

> 口令哈希使用 Argon2id（`console/security/passwords.py`），不是 MD5/SHA。
> 登录失败限流：`FA_LOGIN_RATE_LIMIT_MAX` 次 / `FA_LOGIN_RATE_LIMIT_WINDOW` 秒，超限 `429`。

---

## 9. 部署验收（Console 单机）

```bash
# 1) 容器健康（postgres 必须先是 healthy，console 依赖它的 service_healthy 才启动）
docker-compose -f deploy/docker-compose.yml ps
docker exec flash-agent-postgres-1 pg_isready -U flashagent -d flashagent

# 2) 存活 + 就绪（宿主机执行；若你在别的容器里执行请见 00 章 §3 说明）
curl -s http://127.0.0.1:18000/health
curl -s http://127.0.0.1:18000/ready   # database.alembic_head 应为 0014_backup_metadata

# 3) 登录拿 CSRF
curl -s -c /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -d '{"username":"admin","password":"'"$ADMIN_PW"'"}'

# 4) 当前用户
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/auth/me
```

全部符合预期即 Console 部署完成，继续 `03_frontend.md`。

---

## 代码依据

- 全部环境变量默认值与方言校验：`console/config.py`
- 入口脚本（方言校验 → 迁移 → uvicorn）：`deploy/entrypoint-console.sh`
- 启动预检（连通性/版本/扩展/TLS/head/只读副本/synchronous_commit）与 `/ready` 的 `database` 块：`console/db/dialect/postgres.py`、`console/main.py`（lifespan）
- 迁移：`console/migrations/versions/0001_initial … 0014_backup_metadata`、`scripts/migrate_and_bootstrap.py`
- 存量库导入：`scripts/migrate_sqlite_to_pg.py`（指南：`11_sqlite_to_pg_migration.md`）
- 角色初始化：`console/db/bootstrap.py`、`shared/protocols/roles.py`
- 主密钥加载与轮换约束：`console/security/secretbox.py`
- 会话/CSRF/Origin 校验：`console/api/middleware.py`、`console/api/routes/auth.py`
- 健康/就绪探针：`console/api/routes/health.py`
- 备份/恢复（`pg_dump --format=custom`）：`console/db/backup.py`；镜像内的 `pg_dump`/`pg_restore` 见 `deploy/Dockerfile.console`
- 磁盘阈值：`console/config.py`（`min_free_disk_bytes`）、`console/db/storage.py`（`FA_MIN_FREE_DISK_MB`）；PG 下仅作告警线（`console/db/dialect/postgres.py::capacity`）
