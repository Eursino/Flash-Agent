# 09 · 故障排查（实测经验）

每条都是「现象 → 原因 → 解决」。带有 **实测** 标记的是本套文档验证过程中真实遇到的。

---

## 1. 端口与网络

### 1.1 宿主机 `curl 127.0.0.1:18000` 被拒绝

**实测**：在**另一个容器**的 shell 里访问宿主发布端口失败：

```
$ curl -sv http://127.0.0.1:18100/health
* connect to 127.0.0.1 port 18100 ... failed: Connection refused
```

**原因**：compose 的 `ports:` 把端口发布在 **Docker 宿主机的命名空间**，不是你的容器。

**解决**：

```bash
# 方案 1：在宿主机执行
curl -s http://127.0.0.1:18000/health

# 方案 2：在 compose 网络内的任意容器里用服务名访问
docker exec flash-agent-console-1 python -c \
  "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/ready').read().decode())"

docker run --rm --network flash-agent_default curlimages/curl -s http://console:8000/health
```

### 1.2 端口冲突（18000/18090/18091 已被占用）

**现象**：`docker-compose up` 报 `bind: address already in use`。

**解决**：改端口而不是杀进程：

```bash
FA_CONSOLE_PORT=18100 FA_MOCK_LLM_PORT=18190 FA_MOCK_MCP_PORT=18191 \
  docker-compose -f deploy/docker-compose.yml up -d
```

或换项目名整套隔离（本次验证就是这么做的）：

```bash
docker-compose -p fadoc -f deploy/docker-compose.yml up -d
```

---

## 2. 数据库相关（PostgreSQL）

### 2.1 PG SQLSTATE → HTTP 状态码（先看这张表）

v1.1 起数据库只有 PostgreSQL（SQLite 已退役），错误分类统一走
`console/db/errors.py::classify` → `console/db/dialect/postgres.py::map_db_error`，
再由 `console/api/errors.py::_database_error_response` 落成 HTTP。常量在
`console/db/dialect/postgres.py`：`DISK_FULL_SQLSTATES` / `BUSY_SQLSTATES` /
`UNAVAILABLE_SQLSTATES` / `RETRYABLE_SQLSTATES`。

| SQLSTATE | 含义 | HTTP / 错误码 | 运维含义与处置 |
|---|---|---|---|
| `53100` | disk_full | **507** `STORAGE_FULL`（`retryable=false`） | PG 数据盘满。**本次写入未生效**（事务已回滚）；扩盘/清备份产物后可直接重试 |
| `53200` | out_of_memory | **507** `STORAGE_FULL` | PG 内存耗尽（OOM）。查 `shared_buffers`/`work_mem` 与大查询，别只看磁盘 |
| `53300` | too_many_connections | **503** `DB_BUSY`（`Retry-After: 1`） | 连接数打满，见 §2.6 |
| `55P03` | lock_not_available | **503** `DB_BUSY` | 等锁超过 `lock_timeout`（默认 10s，`FA_PG_LOCK_TIMEOUT_MS`），见 §2.7 |
| `57014` | query_canceled | **503** `DB_BUSY` | 语句超过 `statement_timeout`（默认 30s，`FA_PG_STATEMENT_TIMEOUT_MS`）或被人工取消；优化慢查询 |
| `57P03` | cannot_connect_now | **503** `DB_UNAVAILABLE`（`Retry-After: 5`） | PG 正在启动/关闭中（恢复、重启窗口）；等实例就绪 |
| `08000` / `08001` / `08003` / `08004` / `08006` | 连接类异常 | **503** `DB_UNAVAILABLE` | 网络断/实例不可达；驱动层连不上（没有 SQLSTATE 的 Operational/Interface 错误）同样按此口径落 503 |
| `40001` | serialization_failure | 先**有界重试**（含首次最多 3 次），耗尽后 **503** `DB_BUSY` | 瞬时并发冲突；只对幂等语句自动重试（`console/db/retry.py`）。非幂等操作请客户端带幂等键重试 |
| `40P01` | deadlock_detected | 同上 | PG 已杀掉其中一个事务；查两边的加锁顺序是否相反 |
| 其它（如 `23505` 唯一约束、`42501` 权限） | — | **500** `INTERNAL_ERROR` | 不是「稍后重试」类错误，按业务/权限问题处理（`28P01`/`42501` 更多出现在启动预检与备份子进程，见 §2.5） |

判断口径：`507` = 这次写入确定没生效，可安全重试；`503 DB_BUSY/DB_UNAVAILABLE` = 按
`Retry-After` 退避重试；`500` = 别重试，去查具体错误。

### 2.2 启动预检失败（Console 起不来 / 起来就退出）

**现象**：容器 `Exited`，日志里出现
`PostgreSQL 启动预检失败（fail-closed）：…；…`（`console/db/dialect/postgres.py::verify_startup`）。

```bash
docker logs --tail 80 flash-agent-console-1 | grep -E "postgres startup|启动预检|alembic"
```

**逐条对照**（失败信息 → 原因 → 处置）：

| 失败信息片段 | 原因 | 处置 |
|---|---|---|
| `缺少必需扩展：vector` | 目标实例没装 pgvector | `CREATE EXTENSION IF NOT EXISTS vector;`（外部 PG 必须手工；compose 首次建卷由 `deploy/postgres/initdb/01_extensions.sql` 完成，**已初始化的卷不会再执行**） |
| `非 localhost 的 PG 连接必须使用 sslmode=require/verify-ca/verify-full` | 远程 PG 但 DSN 没有 TLS | DSN 加 `?sslmode=require`（或 `verify-ca`/`verify-full`）；只有测试环境才允许 `FA_ALLOW_INSECURE_PG=1` 放行明文 |
| `数据库迁移未就绪：alembic_version=… expected=…` | 库没迁到当前镜像的 head | `python scripts/migrate_and_bootstrap.py --database-url "$FA_DATABASE_URL"`（或 `docker exec flash-agent-console-1 alembic upgrade head`） |
| `数据库处于只读从库状态（pg_is_in_recovery()=true）` | DSN 指向了流复制从库 | 改连主库；从库只能读，Console 需要写 |
| `synchronous_commit 必须为 on（当前 'off'）` | 有人为吞吐关掉了同步提交 | PG 侧改回 `on`（`ALTER SYSTEM SET synchronous_commit = on;` + reload，或 compose 的 `-c synchronous_commit=on`）；不要绕过 |
| `PostgreSQL 版本过低：server_version_num=…` | 服务端 < 15 | 升级实例（`FA_PG_MIN_SERVER_VERSION` 只用于临时放宽，不建议） |

现场自查（都免口令，走容器内 unix socket）：

```bash
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT pg_is_in_recovery() AS ro, current_setting('synchronous_commit') AS sync_commit,
       current_setting('server_version') AS ver;"
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "SELECT extname, extversion FROM pg_extension ORDER BY 1;" \
  -c "SELECT version_num FROM alembic_version;"
```

> 迁移工具本身可以临时用 `FA_PG_ALLOW_MIGRATIONS_PENDING=1` 放行「head 不一致」，**只给迁移/
> 演练脚本用**；生产 Console 不要设，否则会把"没迁移"当成健康。

### 2.3 `/ready` 一直 503 `status=migrating`

**原因**：PG 下 `migrating` 的判据是 `table_count < EXPECTED_TABLES`（常量 29，见
`console/api/routes/health.py`），即迁移没跑完或跑失败；`status=unavailable` 则是连不上库。

**解决**：

```bash
docker logs flash-agent-console-1 | grep -iE "alembic|migrat|迁移|postgres"
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "SELECT version_num FROM alembic_version;" \
  -c "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename LIKE 'fa\_%';"
docker exec -it flash-agent-console-1 alembic upgrade head
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
```

期望：`table_count=36`（当前迁移链）；`database.alembic_head` 与启动日志里的
`alembic_expected_head` 一致（`/ready` 只回 `alembic_head`，expected 要看启动日志）。
不要用反复 `docker restart` 顶——预检失败会直接退出，重启只是重放同一条错误。

### 2.4 `pg_dump`/`pg_restore` 报 `server version mismatch`

**现象**：

```
pg_dump: error: server version: 16.16; pg_dump version: 15.8
pg_dump: error: aborting because of server version mismatch
```

**原因**：客户端 major **必须 ≥** 服务端 major（低版本客户端不认新版本目录）。镜像里装的是
`postgresql-client-${PG_MAJOR}`（`deploy/Dockerfile.console`，默认 `PG_MAJOR=16`），宿主机/跳板机
上的发行版自带客户端常是 15。

**解决**：

```bash
pg_dump --version                     # 期望 16.x 及以上
# 1) 装同版本客户端（Debian/Ubuntu 用 PGDG 源；RHEL 系装 postgresql16）
# 2) 或用 FA_PG_DUMP_BIN / FA_PG_RESTORE_BIN 前缀把命令转发到 PG 容器执行：
#    FA_PG_DUMP_BIN="docker exec -i flash-agent-postgres-1 pg_dump"
#    FA_PG_RESTORE_BIN="docker exec -i flash-agent-postgres-1 pg_restore"
# 3) 换服务端大版本时同步 build：docker build --build-arg PG_MAJOR=17 ...
```

**症状二**：`pg_restore: error: could not execute query: ERROR: extension "vector" is not available`
→ 目标实例没装 pgvector，先 `CREATE EXTENSION IF NOT EXISTS vector;` 再恢复。

### 2.5 认证 / 权限 / `pg_hba`

| 现象 | 原因 | 处置 |
|---|---|---|
| `28P01` / `password authentication failed for user "flashagent"` | 口令错、没注入，或 `FA_PG_PASSWORD` 与库里的不一致 | 核对 `deploy/.env` 的 `FA_PG_PASSWORD`；手工跑 `pg_dump`/`pg_restore` 时**必须**用 `PGPASSWORD` 环境变量（代码也只经环境变量传，不进 argv）。这类失败多发生在建连阶段（启动预检直接退出、备份 500）；若真在请求期返回，落 **500** `INTERNAL_ERROR`（不在 503 集合里） |
| `42501` / `permission denied for table fa_xxx` | 账号缺表/序列/schema 权限；或恢复出来的对象属主是别人 | 用统一业务角色执行恢复（`--no-owner --no-privileges` 已默认），必要时 `GRANT`/`ALTER ... OWNER TO flashagent`；`CREATE EXTENSION` 需要更高权限 |
| `FATAL: no pg_hba.conf entry for host "10.x.x.x"` | 服务端 `pg_hba.conf` 不放行该网段 | 在 **PG 侧**加 `host all all <cidr> scram-sha-256` 并 reload；客户端怎么改 DSN 都没用 |
| `3D000` / `database "flashagent" does not exist` | 库名写错，或空机器上还没建库 | 核对 `FA_PG_DB`；按 08 章 §1.6 建库并恢复 |

### 2.6 连接数耗尽（`53300 too_many_connections`）

**现象**：接口成片 `503 DB_BUSY`，PG 日志 `FATAL: sorry, too many clients already`；
极端情况下 Console 启动预检都连不上（表现为启动失败）。

**排查**：

```bash
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT current_setting('max_connections')::int AS max_conn,
       (SELECT count(*) FROM pg_stat_activity) AS total,
       (SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction') AS idle_tx;"
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT application_name, state, count(*) FROM pg_stat_activity
GROUP BY 1,2 ORDER BY 3 DESC;"
```

**处置**（顺序别倒）：

1. 先看 `idle in transaction` 是不是残留会话（升级时被 SIGKILL 的旧容器最常见）：
   `SELECT pg_terminate_backend(<pid>);`
2. 再看池参数：`FA_DB_POOL_SIZE`（默认 16）/ `FA_DB_MAX_OVERFLOW`（默认 24）；
   池上限 = 两者之和，必须小于 `max_connections` 留给备份/演练/监控的余量。
   **注意没有 `FA_PG_POOL_*` 这套变量**，别去设不存在的名字。
3. 最后才考虑调大 `max_connections`（compose 里是 `-c max_connections=100`）：PG 每连接约占
   若干 MB 内存，调大要同步看 `shared_buffers`/机器内存。

### 2.7 锁等待 / 死锁（`55P03` / `40P01`）

**`55P03 lock_not_available`**：Console 的 `lock_timeout`（默认 10s）到点 → `503 DB_BUSY`。
说明有会话长期持锁。

```bash
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT pid, application_name, state, now() - xact_start AS xact_age,
       pg_blocking_pids(pid) AS blocked_by, left(query, 80) AS query
FROM pg_stat_activity
WHERE wait_event_type = 'Lock' OR (xact_start IS NOT NULL
      AND now() - xact_start > interval '5 minutes')
ORDER BY xact_start;"
```

处置：先结束业务侧长事务；确认是残留连接再 `pg_terminate_backend`。不要为了"让它过去"
把 `FA_PG_LOCK_TIMEOUT_MS` 调大——那只是把 503 变成更久的挂起。

**`40P01 deadlock_detected`**：PG 会自动杀掉其中一个事务并返回该错误。Console 对**幂等语句**
有有界重试（3 次、指数退避，`console/db/retry.py`），耗尽后 `503 DB_BUSY`
（「数据库并发冲突（重试已耗尽）」）。持续出现说明两条业务路径加锁顺序相反，要改代码而不是
加重试次数。

### 2.8 `ModuleNotFoundError: No module named 'console'`

**实测**（80ec0fbb 及更早镜像，容器内无 `PYTHONPATH`）：

```
File "/app/scripts/migrate_and_bootstrap.py", line 43, in main
    from console.db.fsguard import ...
ModuleNotFoundError: No module named 'console'
```

**原因**：`python scripts/xxx.py` 让 `sys.path[0]=/app/scripts`，**不含 `/app`**；pytest 以仓库根
为 rootdir 运行，`console` 天然可导入，所以单测发现不了（DEF-012）。

**解决**：升级到 2026-11-21 之后的镜像（脚本顶部自带 `sys.path.insert(0, str(ROOT))`）。
**不要**用 `PYTHONPATH=/app` 长期绕过：它会掩盖同类缺陷，且掩盖了 `--database-url` 被
`FA_DATABASE_URL` 覆盖的第二个问题（现在脚本用 `-x db_url` 显式压过环境变量）。
详见 08 章 §2.5.6。

### 2.9 只在 v1.0 遗留库里才会见到的 SQLite 错误（**SQLite 已退役**）

v1.1 的 Console **不接受 `sqlite` URL**：`deploy/entrypoint-console.sh` 对非 `postgresql` 的
scheme 直接 `exit 2`，`scripts/migrate_and_bootstrap.py` 的 `SUPPORTED_BACKENDS` 只剩
`postgresql`。因此下面这些报错只可能来自 **v1.0 遗留库 / 未迁移的旧部署 / SDK 里残留的
SQLite 代码路径**：

| v1.0 报错 | v1.1 等价问题 | 处置 |
|---|---|---|
| `database is locked`（WAL 写锁争用） | `55P03`（锁等待）或 `53300`（连接数）→ 503 `DB_BUSY` | 见 §2.6 / §2.7 |
| `disk I/O error`（换了库文件句柄 / 网络盘） | `53100`（磁盘满）→ 507，或 `08006`（连接断）→ 503 | 见 §2.1；PG 数据卷必须本地盘 |
| 演练报 `no such table: fa_roles` | v1.1 演练只支持 `--dialect postgres`，且自建临时库 | 按 08 章 §1.5 的命令跑（不需要 `env -u FA_DATABASE_URL`） |

存量 SQLite 库的**唯一**出路是导入 PG：`scripts/migrate_sqlite_to_pg.py`
（`--source/--target/--dry-run/--verify-only/--resume/--fresh/--rollback/--upgrade-source/...`，
详见 11 章 `11_sqlite_to_pg_migration.md`）。注意：源库 `-wal` 里若有未 checkpoint 的帧，
工具在**所有模式**下 fail-closed —— 先停 Console，或在源库上跑
`sqlite3 /data/flash_agent_console.db 'PRAGMA wal_checkpoint(TRUNCATE);'` 再执行导入。

---

## 3. 令牌与注册

### 3.1 `409 ENROLLMENT_CONSUMED`

**原因**：一次性令牌已经被用过（或你重放了同一个 curl）。

**解决**：重新签发：

```bash
curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/runtimes/<id>/enrollment \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

### 3.2 令牌过期

**现象**：注册返回 4xx，日志提示令牌无效/过期。默认 TTL 3600s，最大 86400s。

**解决**：重新签发，并注意签发与启动之间的时间差（先签发、后启动容器）。

### 3.3 设备注册后仍显示 `pending`

排查顺序：

1. Runtime/Node 容器日志是否有注册请求/错误：
   `docker logs flash-agent-runtime-1 | tail -50`
2. 容器内能否访问 Console：
   `docker exec flash-agent-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://console:8000/health').read().decode())"`
3. `FA_RUNTIME_ID` 是否与 Console 里的 id 一致（不一致会注册到别的行或报 404）；
4. Node 用的令牌是不是 **node** 类型（runtime/node 令牌不能混用）。

### 3.4 重启后设备反复 `offline`

- 凭证丢了：检查 `/data/credential.json` 是否存在且属主 10001；
- `FA_RUNTIME_STATE_DIR` 没设成 `/data`（最常见！默认 `./var/runtime` 落在容器可写层，重建即丢）；
- Console 刚重启：等 45s 再看（见 08 章 §6）。

---

## 4. WebSocket / 控制通道

### 4.1 `control_connected: false`

**现象**：`GET /health` 返回 `"control_connected":false`，Console 里设备离线。

**排查**：

```bash
# 1) 设备能否解析/访问 Console
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://console:8000/health').read().decode())"
# 2) 凭证是否有效（换一个新的）
# 3) 反向代理是否正确升级（若设备走 nginx）
```

**常见原因**：

| 原因 | 处理 |
|---|---|
| `FA_CONSOLE_URL` 写成宿主机地址但设备在 compose 网络里 | 用服务名 `http://console:8000` |
| 经过 nginx 但没配 WebSocket upgrade | 见 `03_frontend.md` §4 三个必要项 |
| `X-Device-Credential` 失效（凭证被轮换/注销） | 重新签发令牌注册 |
| 时钟漂移 | 开 NTP（信封有 TTL 校验） |

### 4.2 WS 断连后不重连

实现有指数退避（`FA_RECONNECT_BASE_SECONDS` 0.5s → `FA_RECONNECT_MAX_SECONDS` 30s），
正常情况下会自愈。**长时间不恢复**时：

```bash
docker logs fa-runtime-1 2>&1 | grep -i -E "reconnect|control|enroll" | tail -30
```

若日志显示凭证被拒，按 3.1 重新签发；若显示 DNS/连接失败，先修网络。

### 4.3 浏览器收不到实时事件（页面"不刷新"）

**原因**：后端**没有** `/api/v1/ws/events` 端点（V1 不交付），前端降级为有界轮询。

**这不是故障**。页面上任务状态会滞后几秒；超过轮询上限（150 次）后需要手动刷新。
不要尝试配置 `VITE_WS_URL` 指到一个不存在的端点。

---

## 5. 镜像与容器

### 5.1 `docker pull` 卡住不动

**实测**：Docker Hub 不可达时 `docker pull alpine:3.20` 会一直"Pulling fs layer"直到超时。

**解决**：优先使用 v1.4.0 起的国内加速默认值；仍不可达时走 `01_prerequisites.md` §5 的内部 registry / `docker save|load` / 增量构建。

### 5.2 构建失败：基础镜像或依赖源拉不到

先核对 `BASE_IMAGE` / `FA_BASE_IMAGE`、`APT_MIRROR` / `FA_APT_MIRROR`、`PGDG_MIRROR` /
`PGDG_KEY_URL`、`PIP_INDEX` / `FA_PIP_INDEX`、`PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST`
是否被环境变量覆盖为不可达地址（覆盖表见 `01_prerequisites.md` §5）。
若机器上已有 `flash-agent-*` 同系列镜像，可用增量构建（只覆盖源码）。
**注意**：`requirements.txt` 变了就不能用增量构建（镜像里没装新依赖）。

### 5.3 容器启动即退出（非 root 权限）

**现象**：`/data` 写不进去，日志 `Permission denied`。

**原因**：具名卷目录属主是 `root:root`，容器进程是 uid 10001。

**解决**：

```bash
docker run --rm -u root -v <volume>:/data --entrypoint sh <同镜像> -c "chown -R 10001:10001 /data"
```

compose 创建的卷通常没问题（镜像里已 `chown` 过 `/data`），**手工 `docker run` 新建卷**最容易踩。

### 5.4 Node 动作返回 `503 BACKEND_UNAVAILABLE`

**原因**：`FA_NODE_DOCKER_API` 没配，或配置不合法（`http://`、裸 host、`docker.sock` 都会被拒）。
也可能是 mTLS 客户端证书材料缺失/损坏（Docker 26 的 `--tls` 要求客户端证书）。

**解决**：先看 `GET /ready` 的 `docker_tls`（**不用等第一次点"重启"才排查**）：

```bash
docker exec fa-node-a python -c "import json,urllib.request;d=json.load(urllib.request.urlopen('http://127.0.0.1:8092/ready'));print(d['status'], json.dumps(d['docker_tls'], ensure_ascii=False))"
```

| `docker_tls.state` | 处理 |
|---|---|
| `missing` | 三个 `FA_NODE_DOCKER_TLS_CA/CERT/KEY` 都没配：按 04 章 §4.3 配齐（compose 路径确认 `deploy/.env` 与 `FA_NODE_DOCKER_TLS_DIR`） |
| `error` | 看 `error` 字段：文件不存在/半套/`证书与私钥不匹配`/`加密私钥`；容器 uid 10001 读不到私钥 → `chown 10001:10001` + `chmod 600`，修好即自愈（无需重启） |
| `ok` 但仍 503 | 多半是地址不合法或 2376 被防火墙拦；按 04 章 §4.2.4a 验收 |

配置了 `docker.sock` 会被明确拒绝：`禁止使用 docker.sock；请配置 Docker API over TLS`。

### 5.5 升级 Operation `reconcile_required`

**原因**：回滚后仍不健康。

**解决**：按 08 章 §2.4 手工兜底；检查新镜像 `/health`、数据卷是否可写、配置是否兼容。

---

## 6. 配置与密钥

### 6.1 Secret 接口 503 `SECRET_BACKEND_UNAVAILABLE`

**原因**：没注入 `FA_MASTER_KEY`（或长度 < 32）。

**解决**：按 `02_console.md` §3 注入；compose 已用 `${FA_MASTER_KEY:?...}` 强制，缺失会直接起不来。

### 6.2 主密钥轮换后解密失败

**现象**：`409 SECRET_DECRYPT_FAILED` / 提示缺少 `key_version=N` 的主密钥。

**解决**：轮换期间必须同时提供 `FA_MASTER_KEY_PREVIOUS` + `FA_MASTER_KEY_PREVIOUS_VERSION`
（且版本号必须小于当前版本），然后跑 `POST /api/v1/secrets:rekey` 迁移密文。

### 6.3 发布配置 409 `VERSION_NOT_VALIDATED`

**实测**：先 `validate` 再 `publish`，若 validate 返回 `valid:false` 则 publish 被拒。

```json
{"data":{"valid":false,"errors":["provider: Additional properties are not allowed ('api_key' was unexpected)"]}}
```

**原因**：配置体里写了 `api_key`（Schema 明确禁止明文密钥）。

**解决**：删掉 `api_key`，密钥走 Runtime 环境变量 `FA_PROVIDER_API_KEY`（见 07 章 §5.6）。

### 6.4 `409 VERSION_NOT_APPLICABLE`

**原因**：版本所属模板的 scope 不覆盖该 Runtime（例如用了别的 Runtime 的专属模板）。

**解决**：用 `global` / 分组模板发布，或给该 Runtime 单独建模板。

### 6.5 Channel 400 `INVALID_CHANNEL_SETTING`

**实测**：`{"code":"INVALID_CHANNEL_SETTING","message":"未知设置: ['corp_id']"}`

**原因**：企微 Channel 的 settings 是**严格白名单**，没有 `corp_id` 这个键。

**解决**：按 `07_config_secrets.md` §4.1 的键名写（`bot_id`/`app_id`/`agent_id`/…）。

### 6.6 Channel 400 `INVALID_URL`

**实测**：`long_connection_url` 必须是 **http(s)**，写 `wss://` 会被拒。

---

## 7. 测试（L1~L4）相关

| 现象 | 原因 | 处理 |
|---|---|---|
| L2 失败（provider） | Runtime 到模型端点不通 / 配置里 base_url 错 | 在 Runtime 容器内 `curl` 一次模型端点；确认用的是 `http://mock-llm:8090/v1` |
| L3 失败（mcp） | MCP 端点不可达或未配 `FA_MOCK_MCP_URL` | 检查 `http://mock-mcp:8091` 可达；MCP Server 必须是 http 传输 |
| L4 失败（agent_e2e） | 模型返回异常 / 工具策略过严 / 超时太短 | 提高 `timeout_seconds`；确认 `FA_ALLOW_WRITE_TOOLS=0` 时不要测写工具 |
| 测试一直 `running` | 设备离线 / 未回报 | 看 Runtime 日志；测试有服务端超时兜底（`timed_out`） |
| `409` 创建测试 | 缺 `Idempotency-Key` | 加 `-H "Idempotency-Key: <uuid>"` |

> 所有测试在独立 `test_session_id` 里跑，不会污染生产会话；L1 不产生模型调用（`model_calls=0` 是正常的）。

---

## 8. 前端相关

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面空白，控制台报 404 资源 | nginx 没配 SPA fallback | `try_files $uri $uri/ /index.html` |
| 登录成功但马上 401 | 跨**站**导致 Cookie 不发送，或 Secure 与协议不匹配 | 前后端同源部署（详见 03 章 §5/§9.2） |
| 写操作 403 `CSRF_INVALID` | 缺 `X-CSRF-Token` 或值过期 | UI 自动带；curl 从登录响应提取（03 章 §6） |
| 写操作 403 `ORIGIN_NOT_ALLOWED` | Origin 不在白名单（同源 POST 也带 Origin） | 检查 `FA_ALLOWED_ORIGINS` 含实际访问源 |
| 控制台出现 `mockServiceWorker` 日志 | 用了 dev 构建产物 | 用 `npm run build` 的 `dist/`（生产包三层门控剔除 MSW） |
| 页面数据"不自动刷新" | 事件通道 V1 不交付 | 预期行为（有界轮询，03 章 §7） |
| JS 报 MIME 错误 / API 返回 HTML | 静态托管缺 mime.types / 反代未配 | 03 章 §9.4 / §2.1 |

> 前端部署故障的完整排查手册（白屏/401/403/MIME/WS/缓存）见 `03_frontend.md` §9。

---

## 9. 快速定位清单（照着敲）

```bash
# 1) 容器状态
docker-compose -f deploy/docker-compose.yml ps

# 2) Console 就绪（database.storage_profile 必须是 postgresql）
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool

# 3) 设备在线
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/nodes | python3 -m json.tool
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes | python3 -m json.tool

# 4) 单个 Runtime 的状态与漂移
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes/<id>/state | python3 -m json.tool
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/config-drift | python3 -m json.tool

# 5) 日志
docker logs --tail=100 flash-agent-console-1
docker logs --tail=100 flash-agent-runtime-1
docker logs --tail=100 flash-agent-node-a

# 6) 数据库与磁盘（PG）
docker exec -it flash-agent-postgres-1 pg_isready -U flashagent -d flashagent
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT current_setting('server_version') AS ver, pg_is_in_recovery() AS ro,
       (SELECT count(*) FROM pg_stat_activity) AS conn,
       pg_size_pretty(pg_database_size(current_database())) AS db_size;"
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "SELECT version_num FROM alembic_version;"
docker exec flash-agent-postgres-1 df -hT /var/lib/postgresql/data
docker exec flash-agent-console-1 df -hT /data
```

---

## 代码依据

- 数据库服务端/预检/容量：`console/db/dialect/postgres.py`（`verify_startup` / `health` / `capacity` / `map_db_error`）
- 错误码分类与 HTTP 映射：`console/db/errors.py`、`console/api/errors.py`
- 有界重试（`40001`/`40P01`）：`console/db/retry.py`
- 备份/恢复/校验（PG）：`console/db/backup.py`、`console/services/backup_service.py`
- 存量 SQLite → PG 导入：`scripts/migrate_sqlite_to_pg.py`（说明见 11 章）
- 容量阈值（PG 下仅告警）：`console/db/storage.py`、`console/config.py`
- 迁移 env 覆盖：`console/migrations/env.py`
- 注册与令牌：`console/services/runtime_service.py`、`console/api/routes/enroll.py`
- 控制通道：`console/control/hub.py`、`console/control/plane.py`、`runtime/control_client.py`
- 内部口令 fail-closed：`shared/protocols/internal_auth.py`
- 镜像校验：`shared/protocols/images.py`
- 配置校验与发布：`console/services/config_service.py`、`shared/protocols/config_schema.py`
- Channel 白名单：`console/services/resource_service.py`
- 前端降级：`frontend/flash-agent-frontend/src/utils/jobEvents.ts`
