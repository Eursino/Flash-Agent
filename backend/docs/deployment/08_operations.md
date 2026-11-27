# 08 · 运维手册（备份 / 升级 / 日志 / 监控 / 磁盘满）

---

## 1. 备份

### 1.1 在线备份 API（推荐）

v1.1 起 PostgreSQL 是唯一数据库形态，备份 = `pg_dump --format=custom`（自定义归档，`.dump`），
实现见 `console/db/backup.py::create_postgres_backup()`。SQLite 的 Online Backup API 已随
SQLite 退役（v1.0 文档里的 `.db` 快照口径不再适用）；存量 SQLite 库的导入见 11 章
`11_sqlite_to_pg_migration.md`。

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/backups \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

201 响应（v1.1 起带 `db_dialect` / `backup_format` / `server_version` 三个元数据字段）：

```json
{"id":"77595f77-0398-4c75-8a78-8d92bfaabdab",
 "file_path":"/data/backups/flash_agent_console-20261125T013252Z-71c7fe53.dump",
 "status":"succeeded",
 "size_bytes":105288,
 "checksum":"4bbe5cec…",
 "started_at":"2026-11-25T01:32:52.390958Z",
 "completed_at":"2026-11-25T01:32:53.105022Z",
 "error_message":null,
 "db_dialect":"postgresql",
 "backup_format":"custom",
 "server_version":"16.16"}
```

服务端实际执行的命令（`console/db/backup.py`）：

```
pg_dump --format=custom --no-owner --no-privileges --no-password \
        --dbname <db> --host <host> --port <port> --username <user>
```

- 口令只经 `PGPASSWORD` 传给子进程，**绝不进 argv / 日志 / 异常文本**；
- 先写同目录隐藏临时文件 `.<正式文件名>.partial-<随机码>`，`pg_restore --list` 校验通过才
  `os.replace` 成正式文件名 —— **失败不留半截备份**（`pg_dump` 非 0 退出、超时、校验失败都会
  删掉临时文件）；
- 子进程超时 `FA_PG_BACKUP_TIMEOUT_SECONDS`（默认 `900` 秒），防止 `pg_dump` 卡住把请求线程拖死；
- 产物落 `FA_BACKUP_DIR`（compose 里是 `/data/backups`），文件名
  `flash_agent_console-<UTC 时间戳>-<backup_id 前 8 位>[-<label>].dump`；
- 需要把 `pg_dump` 转给别的机器/容器执行时，用 `FA_PG_DUMP_BIN` / `FA_PG_RESTORE_BIN` 配
  **命令前缀**（按 shell 词法切分，如 `ssh db-host docker exec -i flash-agent-postgres-1 pg_dump`）；
  生产正常部署不需要——镜像里已装 `postgresql-client-16`。

备份列表（分页，`page` 从 1 起、`page_size` 上限 100）：

```bash
curl -s -b /tmp/fa.cookies "http://127.0.0.1:18000/api/v1/backups?page=1&page_size=20"
```

### 1.2 校验

```bash
curl -s -b /tmp/fa.cookies \
  http://127.0.0.1:18000/api/v1/backups/77595f77-0398-4c75-8a78-8d92bfaabdab/verify
```

响应形如（`pg_restore --list` 的解析结果）：

```json
{"integrity":"ok",
 "dialect":"postgresql",
 "backup_format":"custom",
 "archive_format":"CUSTOM",
 "server_version":"16.16",
 "database":"flashagent",
 "toc_entries":231,
 "tables":["fa_audit_events","fa_backups","fa_canary_releases","fa_channels","…","fa_users"],
 "checksum":null}
```

校验只跑 `pg_restore --list`：**只读归档本身，不连数据库、不需要任何凭据**，所以可以在没有
生产库访问权的机器上做（把 `.dump` 拷出来就能验）。归档被截断/损坏/不是 custom 格式时
`pg_restore` 退出码非 0 → API 返回 `409 BACKUP_INVALID`；备份记录查不到 → `404`。

判据：`integrity=ok`、`archive_format=CUSTOM`、`tables` 非空且表数与源库一致（当前迁移链
36 张 `fa_` 表；`alembic_version` 不计入 `tables`）。

命令行等价：

```bash
# 归档可解析 + 表清单（不连库、不需口令）
pg_restore --list /var/backups/flash_agent_console-20261125T013252Z-71c7fe53.dump
# 只数表：TABLE DATA 条目数 = 表数
pg_restore --list /var/backups/flash_agent_console-20261125T013252Z-71c7fe53.dump \
  | grep -c 'TABLE DATA'
```

### 1.3 备份策略建议

| 项 | 建议 |
|---|---|
| 频率 | 变更前（升级前手动/自动各一次）+ 每日定时 |
| 保留 | 本地 7 天；异地 30 天 |
| 异地 | `rsync /data/backups/ backup-host:/fa-backups/`（**只同步备份产物**；PG 数据卷不参与） |
| 恢复演练 | 每季度按 §1.5 跑一次（PG 演练自建临时库，不碰生产库） |

**卷的边界（v1.1）**：

- PG 数据卷 `postgres-data`（容器内 `/var/lib/postgresql/data`）**必须本地盘**：PG 依赖本地
  fsync 与文件锁语义，落在 NFS/SMB 上会带来损坏风险（与 v1.0「SQLite 热库必须本地盘」
  同源，但对象从库文件换成了数据目录）；
- Console 的 `/data`（`console-data` 卷）只放备份产物与运行期临时文件，`FA_BACKUP_DIR`
  指向 `/data/backups`；备份产物可以再同步到 NFS/对象存储（**同卷不算备份**）。

定时任务示例（宿主机 crontab）：

```cron
0 3 * * * /opt/flash-agent/bin/backup.sh >> /opt/flash-agent/logs/backup.log 2>&1
```

`backup.sh` 里用服务账号的会话 Cookie 调 API（或用带 `backups:write` 权限的专用账号），失败要告警。

### 1.4 恢复（恢复到全新空库 → 切库）

PG 没有「库文件」，也没有 SQLite 那种文件级 `.pre-restore` 安全副本。`restore_postgres_backup()`
（`console/db/backup.py`）的等价兜底是**恢复前拒绝**：

1. 目标库必须**已存在**（函数不建库，避免误建）；
2. 目标库 `public` schema 内不得有**任何**对象（表 / 序列 / 枚举类型都算）；
3. 目标库不得是源库本身；
4. `pg_restore --single-transaction --exit-on-error`：要么整体成功，要么整体回滚，**不留半截 schema**。

所以「就地恢复」的实际形态是：**恢复到新空库 → 核对 → 把 Console 切到新库**（旧库改名前保留取证）。

```bash
# 1) 建空库（源库仍在服务，互不影响）
docker exec -it flash-agent-postgres-1 createdb -U flashagent flashagent_restore

# 2) 恢复归档（在 console 容器里跑：那里有 pg_restore，归档也在 /data/backups）
#    口令经 PGPASSWORD 注入（取自 deploy/.env 的 FA_PG_PASSWORD；不要写死、不要进 history）
docker exec -e PGPASSWORD="***" flash-agent-console-1 pg_restore \
  --no-owner --no-privileges --single-transaction --exit-on-error \
  --host postgres --port 5432 --username flashagent --dbname flashagent_restore \
  /data/backups/<file>.dump

# 3) 核对：表数 + alembic head（期望 36 张 fa_ 表、head 与备份时点一致）
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent_restore \
  -c "SELECT version_num FROM alembic_version;" \
  -c "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename LIKE 'fa\_%';"
```

切换（`ALTER DATABASE ... RENAME` 要求该库上没有活动连接，所以先停 Console）：

```bash
docker stop -t 90 flash-agent-console-1
docker exec -it flash-agent-postgres-1 psql -U flashagent -d postgres \
  -c "ALTER DATABASE flashagent RENAME TO flashagent_broken_$(date -u +%Y%m%d);" \
  -c "ALTER DATABASE flashagent_restore RENAME TO flashagent;"
docker-compose -f deploy/docker-compose.yml up -d --no-deps console
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
```

> `.pre-restore` 语义的替代：**旧库改名为 `flashagent_broken_<日期>` 留在原地**，确认新库
> 正常（`/ready` 200、抽查数据）后再手工 `DROP DATABASE` 回收；不要在没验证前删。
>
> **停机窗口**只有「停 Console → 两条 `ALTER DATABASE ... RENAME` → 起容器」这几秒；建库与
> `pg_restore` 都在服务期完成（源库只被 `pg_dump` 读过一次）。但 `pg_restore` 会吃 IO 与
> CPU，放在低峰做；恢复期间别同时跑备份或演练。
>
> 不要对**正在使用的库**直接 `pg_restore`（非空库会被拒绝，`--clean` 覆盖也会把并发连接/权限
> 搅乱）；也不要把归档恢复回源库本身（函数显式拒绝）。

程序化路径（演练脚本走的就是这条路，返回 JSON 报告）：

```bash
docker exec flash-agent-console-1 python -c "
from console.db.backup import restore_postgres_backup
print(restore_postgres_backup('/data/backups/<file>.dump',
      'postgresql+psycopg://flashagent:***@postgres:5432/flashagent_restore'))"
```

> 这条路径的 DSN 会出现在容器内 `ps` 与 shell history 里；生产恢复优先用上面的
> `pg_restore + PGPASSWORD`，把这句留给演练/一次性核对。

### 1.5 备份/恢复演练（13 项断言）

```bash
# PG 演练：自建 fa_drill_src_* / fa_drill_dst_* 两个临时库，跑完 DROP（WITH (FORCE)）
python scripts/backup_restore_drill.py \
  --dialect postgres \
  --pg-url "postgresql+psycopg://flashagent:<password>@postgres:5432/flashagent" \
  --workdir /tmp/fa-drill --report /tmp/drill.json
```

参数（`--help` 实读，只有这五个）：`--workdir`（默认系统临时目录）、`--report`（JSON 报告路径）、
`--keep`（保留工作目录；默认本就保留）、`--dialect`（可选值只有 `postgres`，也是默认值）、
`--pg-url`（默认取 `FA_TEST_PG_URL` → `FA_DATABASE_URL`）。

前提与注意：

- `--pg-url` 的账号要能 **CREATEDB / DROP DATABASE**（演练建两个临时库，结束删除）；
- 容器/宿主要有 `pg_dump`/`pg_restore`（镜像里是 `postgresql-client-16`）；
- 演练**不触碰** `FA_DATABASE_URL` 指向的生产库（临时库都是新建的），所以 v1.0 那条
  `env -u FA_DATABASE_URL` 的坑在 PG 演练下不存在；但它会对临时库跑 `alembic upgrade head`
  建全套表，**别在业务高峰跑**。

实测输出（13/13 PASS，`docs/evidence/v11_w3_4/pg_drill.json`）：

```
[PASS] 临时库创建成功（源库 + 空目标库）
[PASS] 源库迁移到 head（alembic_head 非空）
[PASS] 源库表数量 >= 36
[PASS] 容量快照含库大小与表膨胀估算
[PASS] pg_dump -Fc 产物已生成
[PASS] 备份元数据完整（dialect/format/server_version）
[PASS] pg_restore --list 校验通过且表数与源库一致
[PASS] 备份后变更已写入（用户数 +1）
[PASS] pg_restore 恢复到全新空库成功
[PASS] 恢复后表数量与源库一致
[PASS] 恢复后 alembic head 与备份时点一致
[PASS] 恢复后逐表行数与备份时点完全一致
[PASS] 备份后新增的用户不在恢复库里
{"passed": true, "dialect": "postgresql", "rows_total": 5}
```

关键数字（同上证据）：归档 105,288 B、`format=custom`、`server_version=16.16`、TOC 231 条、
`TABLE DATA` 36 张、`alembic_head=0014_backup_metadata`；恢复后逐表行数与备份时点完全一致。

> **演练库残留**：脚本在 `finally` 里 `DROP DATABASE ... WITH (FORCE)`；若中途 Ctrl-C，
> 手工清：`docker exec -it flash-agent-postgres-1 psql -U flashagent -d postgres -c "DROP DATABASE IF EXISTS fa_drill_src_<tag> WITH (FORCE);"`。

### 1.6 空机器恢复（灾难恢复）

```bash
# 1) 新机器：起 PG（空卷初始化时会执行 deploy/postgres/initdb/01_extensions.sql 建 vector 扩展）
docker-compose -f deploy/docker-compose.yml up -d postgres

# 2) 建空库（恢复目标；rename 到正式库名放到第 4 步）
docker exec -it flash-agent-postgres-1 createdb -U flashagent flashagent_restore

# 3) 归档拷进 PG 容器再恢复（容器内 unix socket 免口令；--single-transaction 不留半截）
docker cp /opt/fa-backups/<file>.dump flash-agent-postgres-1:/tmp/restore.dump
docker exec -it flash-agent-postgres-1 pg_restore \
  --no-owner --no-privileges --single-transaction --exit-on-error \
  -U flashagent -d flashagent_restore /tmp/restore.dump

# 4) 空库改名让位，恢复库接正式库名，再起 Console
docker exec -it flash-agent-postgres-1 psql -U flashagent -d postgres \
  -c "ALTER DATABASE flashagent RENAME TO flashagent_empty;" \
  -c "ALTER DATABASE flashagent_restore RENAME TO flashagent;"
docker-compose -f deploy/docker-compose.yml up -d console
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
# 期望 status=ok、database.storage_profile=postgresql、database.alembic_head 与归档一致、table_count=36
```

归档本身是完整库（含 schema 与 `alembic_version`），**不需要先跑迁移**；Console 首次启动仍会
执行 `alembic upgrade head`（已在 head 上则无操作，归档 head 比镜像旧时会自动前进——所以
**先恢复、再确认 head**，或干脆先把镜像换到与归档一致的版本）。

> 新集群必须有 `vector` 扩展（initdb 脚本只对**首次**创建的数据卷生效）。外部 PG（RDS/自建）
> 要手工 `CREATE EXTENSION IF NOT EXISTS vector;`，否则 Console 启动预检 fail-closed。

---

## 2. 升级与回滚

### 2.1 升级 Runtime 镜像（管理面驱动）

```bash
curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/runtimes/$RT1/operations \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -H "X-CSRF-Token: $CSRF" -H "Idempotency-Key: upgrade-$RT1-$(date +%s)" \
  -d '{"operation_type":"upgrade","params":{"target_image":"flash-agent-runtime:0.2.0"}}'
```

规则（代码强制）：

| 规则 | 违反时 |
|---|---|
| `target_image` 必须是固定 tag 或 `sha256` digest | `400 INVALID_IMAGE`（实测：`必须使用固定 tag 或 sha256 digest（禁止 latest）`）|
| 必须带 `Idempotency-Key` | `400 IDEMPOTENCY_KEY_REQUIRED`（实测）|
| `upgrade` 前自动做一次在线备份，`backup_id` 写进 `params` | 备份失败则 Operation 不创建 |
| `skip_backup:true` 必须同时给 `reason` | `400 BACKUP_SKIP_REASON_REQUIRED` |
| 参数白名单：`grace_period_seconds / target_image / backup_id / reason / require_healthy_after / skip_backup` | `400 INVALID_OPERATION_PARAMS` |

阶段事件（`GET /api/v1/operations/{id}`）：

```
queued → backup_verified → draining → stopping → recreating → health_checking → online
```

失败分支：

| 失败点 | 结果 |
|---|---|
| 备份失败 | Operation 不创建（507/500） |
| 新容器创建失败 | 旧容器改回原名并启动，`rolled_back` |
| 新镜像健康检查失败 | 自动回滚旧镜像，`error=upgrade_failed_rolled_back` |
| 回滚后仍不健康 | `reconcile_required`（不谎报成功，需人工介入） |

**数据卷始终保留**：重建时原样复制 `HostConfig.Binds`，Operation 详情 `result.volumes` 可核对。

### 2.2 实测：Node 未配置 Docker API 时的真实结局

这是测试服务器最容易遇到的情况 —— 装了 Node 但没配 `FA_NODE_DOCKER_API`：

```json
{"status":"failed","phase":"rejected",
 "params":{"target_image":"flash-agent-runtime:0.1.0","backup_id":"798db466-..."},
 "events":[{"phase":"queued","message":"已受理，等待下发"},
           {"phase":"rejected","message":"Node 拒绝执行：容器后端不支持归属 Label 校验"}]}
```

要点：**升级前备份已经做了**（`params.backup_id` 有值），失败原因写得很明确。
按 04 章 §4 配好 TLS Docker API 再重试即可。

### 2.3 显式回滚

```bash
curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/runtimes/$RT1/operations \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -H "X-CSRF-Token: $CSRF" -H "Idempotency-Key: rollback-$RT1-$(date +%s)" \
  -d '{"operation_type":"rollback","params":{"target_image":"flash-agent-runtime:0.1.0"}}'
```

### 2.4 手工兜底（管理面不可用时）

```bash
docker stop fa-runtime-1
docker run -d --name fa-runtime-1 --network flash-agent_default \
  --label com.flashagent.managed=true \
  --label com.flashagent.node_id=<node_id> \
  --label com.flashagent.runtime_id=<runtime_id> \
  -e FA_RUNTIME_ID=<runtime_id> -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_RUNTIME_STATE_DIR=/data -e FA_RUNTIME_INTERNAL_TOKEN=<原值> \
  -v fa-rt-1-data:/data -v fa-rt-1-workspace:/workspace \
  flash-agent-runtime:0.1.0        # 卷名保持不变，数据不丢
```

### 2.5 Console 升级（标准规程）

Console 是唯一写入者；v1.1 起数据库换成 PostgreSQL，**没有**进程内写闸（多写者由 MVCC 与行锁
保证），但启动期有**fail-closed 的 PG 预检**（连通性/版本/`vector` 扩展/`alembic head`/只读从库/
`sslmode`）。升级 = 换镜像重建，但**必须先优雅停止旧容器，再启动新容器**。

> 禁止在**正在运行**的 Console 上直接 `docker-compose up -d`（配置/镜像变更会触发
> recreate，等于 SIGKILL 掉旧容器）或 `docker restart` 换镜像：旧容器可能在提交事务的瞬间被杀，
> 连接被强拆后残留 `idle in transaction` 会话，`ALTER DATABASE`/`DROP DATABASE` 之类维护动作会
> 被这些会话挡住（PG 报 `55006`/锁等待），表现为"升级后维护操作一直卡住"。
> 2026-11-21 测试服务器事故（v1.0：NFS 上的 SQLite 热库 + 写闸预算击穿）的复盘见 02 章 §4.1——
> 结论对 PG 仍然成立：**先停再起，别热换镜像**。

#### 2.5.1 升级前检查（每次都要做）

```bash
# 1) 备份（在线备份 API；产物是 pg_dump custom 归档，落 FA_BACKUP_DIR）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/backups \
  -H "X-CSRF-Token: $CSRF" -H 'Origin: http://localhost:5173'
# 记下返回的 id 并立刻校验一次：
curl -s -b /tmp/fa.cookies \
  http://127.0.0.1:18000/api/v1/backups/<backup_id>/verify

# 2) PG 预检一：/ready 的 database 块（storage_profile 必须是 postgresql）
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
# 逐项看：
#   status == "ok"
#   database.storage_profile == "postgresql"
#   database.alembic_head        == 迁移链 head（与第 3) 步启动日志的 alembic_expected_head 比）
#   database.table_count         >= 29（当前迁移链产出 36 张）
#   database.in_recovery         == false     ← true 说明连到了只读从库
#   database.synchronous_commit  == "on"
#   database.server_version      == "16.x"（预检要求 server_version_num >= 150000）

# 3) PG 预检二：必需扩展 vector 与 head（缺 vector 会 fail-closed 拒绝启动）
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "SELECT extname, extversion FROM pg_extension ORDER BY 1;"
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "SELECT version_num FROM alembic_version;"
# 启动日志同时给出 alembic_head 与 alembic_expected_head，两者必须一致：
docker logs --tail 50 flash-agent-console-1 | grep "storage_profile="
# 期望：storage_profile=postgresql schema_version={'alembic_head': '…', 'alembic_expected_head': '…', …} write_gate=False

# 4) 记录回滚基线：当前镜像 tag/digest 与 /ready 输出
docker inspect --format '{{.Config.Image}} {{.Image}}' flash-agent-console-1
curl -s http://127.0.0.1:18000/ready

# 5) 确认窗口内没有正在执行的 Operation / 备份任务
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/operations

# 6) 确认两个卷的真实落点：PG 数据卷必须本地盘，备份目录可以在共享盘
docker inspect --format '{{range .Mounts}}{{.Type}} {{.Source}} -> {{.Destination}}{{"\n"}}{{end}}' \
  flash-agent-postgres-1
docker exec flash-agent-postgres-1 df -hT /var/lib/postgresql/data
# 期望：postgres-data 的源路径在本地盘（**不是** nfs4/cifs/fuse.sshfs）——PG 依赖本地 fsync。
docker exec flash-agent-console-1 df -hT /data
# 这里只放备份产物与临时文件；在 NFS 上也不会损坏数据库（只影响备份 IO 速度）。
# 注意：在"工作区本身挂在 NFS 上"的机器上把 NFS 子目录 bind 进容器，docker daemon 可能
# 静默换成它自己磁盘上的空目录（容器内 df 显示 xfs/ext4）——所以看容器内 df，不要只看
# compose 的 volumes 写法。
```

#### 2.5.2 标准升级步骤（优雅停止 → 起新容器）

```bash
# 1) 先优雅停止（-t 90：给在途事务提交/连接池释放/生命周期钩子留足时间）
docker stop -t 90 flash-agent-console-1
docker ps -a --filter name=console     # 确认状态是 Exited，而不是 Restarting

# 2) 换镜像（compose 里改 image tag 或重新 build）；此时容器已停，
#    up -d 是"启动新容器"，不是"强杀正在跑的容器"
docker-compose -f deploy/docker-compose.yml up -d --no-deps console

# 3) 验证：entrypoint 先跑 alembic upgrade head（PG 连通性/版本/扩展/TLS 由预检承担），
#    再起 uvicorn；启动期 PG 预检失败会直接退出，不会带病接流量
docker logs --tail 50 flash-agent-console-1 | grep -E "entrypoint|storage_profile=|postgres startup"
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
```

等待 `/ready` 返回 `200`、`database.storage_profile=postgresql`、`database.alembic_head` 与预期
head 一致、`table_count` 符合预期（02 章 §6）才算完成。`/ready` 返回 503
`status=migrating` 说明迁移没跑完，按 09 章 §2.2 处理，不要反复 `restart`。

4) **全栈一致性**：`--no-deps console` 不会重建 mock-llm / mock-mcp（它们与 console 共用
`Dockerfile.console` 但算独立服务/独立构建，不在依赖链上），**必须**按 §2.5.5 单独
`up -d mock-mcp mock-llm` 并做 `docker ps` + digest 一致性核对；否则会出现"console 是新版、
mock 是旧版"的隐性不一致。

**禁止清单：**

| 禁止做法 | 真实后果 |
|---|---|
| 在运行中的 Console 上 `docker-compose up -d`（触发 recreate） | 旧容器被 SIGKILL；在途事务被强拆，PG 侧可能残留失效会话与锁等待，维护动作（`ALTER/DROP DATABASE`）被挡住 |
| `docker restart` 换镜像 / `--force-recreate` | 没有优雅停止窗口，同上 |
| 升级同时把 `FA_DATABASE_URL` 改到另一个库 | 新库是空的，旧数据"消失"；要换库先按 2.5.3 用 pg_dump/pg_restore 搬 |
| 升级前不备份就赌"迁移只加不删" | 回滚代码不会回滚 schema，只能 `alembic downgrade`（显式、逐版本）或从归档恢复 |

#### 2.5.3 数据库迁移 / 换实例（含把数据卷从 NFS 挪到本地盘）

PG 没有「整目录拷三件套」这回事：数据目录只能在**停库**后整体搬运，而且 `cp -a $PGDATA`
只对「同版本、同 OS、停机」成立，跨大版本迁移必须走 `pg_dump` → `pg_restore`。
标准路径（换机器、换实例、把数据从网络盘挪到本地盘都用它）：

```bash
# 1) 先停写入口（备份本身可以在线做，切换必须静默）
docker stop -t 90 flash-agent-console-1

# 2) 从旧实例导出 custom 归档（-Fc 等价于 --format=custom）
docker exec -e PGPASSWORD="***" flash-agent-console-1 pg_dump \
  --format=custom --no-owner --no-privileges --no-password \
  --host <old-host> --port 5432 --username flashagent --dbname flashagent \
  -f /data/backups/migrate-$(date -u +%Y%m%dT%H%M%SZ).dump

# 3) 新实例建空库 + 恢复（细节同 §1.4）
docker exec -it flash-agent-postgres-1 createdb -U flashagent flashagent
docker cp /data/backups/migrate-<stamp>.dump flash-agent-postgres-1:/tmp/migrate.dump
docker exec -it flash-agent-postgres-1 pg_restore --no-owner --no-privileges \
  --single-transaction --exit-on-error -U flashagent -d flashagent /tmp/migrate.dump

# 4) 换 DSN 指向新实例（compose 的 FA_PG_USER / FA_PG_PASSWORD / FA_PG_DB，
#    或整条 FA_DATABASE_URL），再起 Console
docker-compose -f deploy/docker-compose.yml up -d --no-deps console
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
```

规则：

1. **别 `cp -a` 活着的 `$PGDATA`**：运行中拷贝拿到的是撕裂页，恢复后是坏库；停库拷贝也只在
   同版本同 OS 下成立，跨大版本必须 dump/restore。
2. PG 数据卷 `postgres-data` **永远放本地盘**（fsync / 文件锁语义）；备份产物目录
   `/data/backups` 可以放 NFS/对象存储（见本章 §1）。
3. 恢复后先核对再起服务：`table_count=36`、`alembic_head` 与归档一致
   （`SELECT version_num FROM alembic_version;`）。
4. 换主机后启动预检会重新校验：目标实例必须有 `vector` 扩展
   （`CREATE EXTENSION IF NOT EXISTS vector;`）；非 localhost 必须 `sslmode=require`
   （只有测试环境才允许 `FA_ALLOW_INSECURE_PG=1` 放行明文），否则 fail-closed 拒绝启动。

#### 2.5.4 回滚

```bash
# 同一套"先停再起"：先优雅停止，再换回旧镜像
docker stop -t 90 flash-agent-console-1
# compose 里改回旧 image tag（或 docker tag 回旧镜像）
docker-compose -f deploy/docker-compose.yml up -d --no-deps console
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
```

**回滚 Console 代码不会自动回滚 schema**：新版本已经跑过的 `alembic upgrade head` 留在库里。
旧代码遇到新增列/表通常还能跑（迁移大多只加不删），但不要赌。PG 上降级是**显式动作**，
两种处置：

```bash
# A) 只回退 schema（逐版本；先看当前版本与目标版本，确认该版本 downgrade 无损）
docker exec -it flash-agent-console-1 alembic current
docker exec -it flash-agent-console-1 alembic downgrade -1
#   也可以给目标版本：alembic downgrade <revision_id>

# B) 从归档恢复到回退时点的库（§1.4：恢复到新空库 → 改名前切库），旧库留作取证
```

判据：回滚后 `/ready` 的 `alembic_head` 与 2.5.1 记录的基线一致、`table_count` 不减少；
需要更深回退就用归档恢复（§1.4 / §1.6），**不要手工改 schema**。

#### 2.5.5 全栈升级 checklist（console / mock-llm / mock-mcp）

`deploy/docker-compose.yml` 里 **mock-llm 与 mock-mcp 用同一个 `deploy/Dockerfile.console` 构建**
（只是 `command` 不同），但它们是**独立服务、独立构建**，不在 console 的依赖链上：
`docker-compose up -d --no-deps console` 只重建 console，两个 mock 容器会继续跑**旧镜像**，
全栈版本从此不一致（表现为前端"契约对不上"、mock 端行为与新代码不符，而 `docker ps` 的
tag 看起来"都是 latest"）。

升级 Console 后**必须**逐条执行：

```bash
# 1) mock-mcp 不随 console 依赖链重建 → 单独 up -d（mock-llm 同理，只要它的镜像/配置有变更）
docker-compose -f deploy/docker-compose.yml up -d --no-deps mock-mcp mock-llm

# 2) 全栈版本一致性核对：镜像 tag **与 digest** 一起看（tag 可能被就地重建复用）
docker ps --format '{{.Names}}\t{{.Image}}' | sort
docker inspect --format '{{.Name}} {{.Config.Image}} {{.Image}}' \
  flash-agent-console-1 flash-agent-mock-llm-1 flash-agent-mock-mcp-1
# 判据：三者 {{.Image}} 的 sha256 相同（同源镜像），且与新构建出来的 digest 一致。
# 任何一个不同 → 该容器没重建，回到第 1 步单独 up -d，不要跳过。

# 3) 契约核对：live spec 的 paths 数必须等于仓库契约的 paths 数（防"导出假差"误判）
curl -s http://127.0.0.1:18000/openapi.json | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["paths"]))'
python3 -c 'import json;print(len(json.load(open("docs/contracts/openapi.json"))["paths"]))'
# 两者不等时先确认容器代码版本（`docker exec flash-agent-console-1 git rev-parse HEAD`
# 不适用时看镜像是哪个 commit/tag 构建的），再用同 commit 重新导出契约：
#   python scripts/export_openapi.py --output ../../docs/contracts/openapi.json
```

> **2026-11-21 实测教训**：mock-mcp 未随 console 升级重建，导致全栈版本不一致；
> 另有一次「live 77 paths vs 导出 79 paths」的疑似契约漂移，实测核对结论是**导出无假差**
> ——HEAD 上 `create_app().openapi()`、真实 uvicorn 的 `/openapi.json`、`docs/contracts/openapi.json`
> 三者均为 79 paths 且逐 path 一致（证据 `docs/evidence/def012/openapi_live_http.log`、
> `openapi_paths_history.log`：历史 commit 的 paths 数只会是 73/74/79，从未出现 77）。
> 即 77 来自**运行中的容器不是在该 commit 上重新构建**，按上面第 2 步核对 digest 即可定位。

#### 2.5.6 已废弃：DEF-012 的 `PYTHONPATH=/app` 临时绕过（升级后必须删除）

80ec0fbb 及更早的 console 镜像里，`python scripts/migrate_and_bootstrap.py` 直接执行时
`sys.path[0]=/app/scripts`（不含 `/app`），首次 `from console.*`（v1.0 时期是迁移前的
fsguard 检测；v1.1 是 URL 方言校验）会 `ModuleNotFoundError: No module named 'console'`。
当时的临时绕过是给 console 容器加：

```yaml
# ❌ 仅在旧镜像上临时可用，2026-11-21 修复后必须删除
environment:
  PYTHONPATH: /app
```

**当前状态：已在代码层修复**（脚本顶部自带 `sys.path.insert(0, str(ROOT))`，任何启动方式
都生效；回归用例 `tests/test_script_entrypoints.py` 以子进程 + 清空 `PYTHONPATH` 复刻
entrypoint 调用）。因此：

1. 升级到修复后的镜像时，**删掉 compose override 里的 `PYTHONPATH`**，否则会长期掩盖
   脚本自身的路径缺陷（`PYTHONPATH` 一兜，任何 `python scripts/*.py` 都"碰巧"能跑，
   同类缺陷无法在部署时暴露）；
2. 删除后用反馈里的原始命令自证一次（不带 `PYTHONPATH`，期望 `container_exit=0`）。
   SQLite 退役后自证要指向一个**一次性的 PG 库**（脚本只迁 PostgreSQL）：
   ```bash
   docker exec -it flash-agent-postgres-1 createdb -U flashagent fa_smoke
   docker run --rm --network container:flash-agent-console-1 --entrypoint sh \
     flash-agent-console:<新tag> -c \
     'cd /app && python scripts/migrate_and_bootstrap.py \
        --database-url "postgresql+psycopg://flashagent:$FA_PG_PASSWORD@postgres:5432/fa_smoke" \
        --admin-username admin --admin-password "$FA_BOOTSTRAP_ADMIN_PASSWORD"'
   docker exec -it flash-agent-postgres-1 dropdb -U flashagent fa_smoke
   ```
   （口令走环境变量/密管注入；文档与测试里都不再保留曾用于 live 验收的口令字面量 ——
   快审 MINOR-02。）

补充（快审 INFO-01）：`deploy/entrypoint-console.sh` 开头会 `cd` 到仓库根，
因此 `sh /app/deploy/entrypoint-console.sh`（或 `docker run -w /` 后调用）都能正常启动。
v1.1 起 entrypoint 不再调用 `console.db.fsguard`（那是 v1.0 SQLite 热库守卫），改为先做
URL 方言校验、再 `alembic upgrade head`、最后起 uvicorn。

### 2.6 灰度（多 Runtime）

分组 + 灰度接口：

```bash
# 建组、加成员
curl -s -X POST http://127.0.0.1:18000/api/v1/runtime-groups -d '{"name":"canary-a"}' ...
curl -s -X POST http://127.0.0.1:18000/api/v1/runtime-groups/<gid>/members -d '{"runtime_ids":[...]}' ...

# 灰度：先发布版本（/config-versions/<vid>/publish），再建灰度（只下发试点 1 台）
curl -s -X POST http://127.0.0.1:18000/api/v1/runtime-groups/<gid>/canary \
  -H 'Idempotency-Key: canary-<n>' \
  -d '{"config_version_id":"<vid>","pilot_runtime_id":"<rid>","batch_size":1}' ...
# 人工确认推进（试点应用 + 健康通过后逐批扩大）
curl -s -X POST http://127.0.0.1:18000/api/v1/canary/<canary_id>/advance ...
# 取消（停止扩大，未下发成员保持原配置）
curl -s -X POST http://127.0.0.1:18000/api/v1/canary/<canary_id>/abort ...
```

建议节奏：`batch_size` 逐批扩大 → 观察 L1~L4 与指标 → 全量。任何一批 `last_good` 没推进就停。

**下发面语义（CFG-008 / R2 MAJOR-N1，必须按此操作）**

- 灰度活跃期（`pending` / `pilot_applied` / `expanding`），**下发面只包含试点与已确认批次**：
  控制面按**成员**门控（不是按版本）—— 灰度成员只要不在已确认下发面内，它的 `desired`
  指向哪个版本都不会被下发（发布、`config:apply`、批量发布都一样）。爆炸半径由批次决定。
- 灰度活跃期**不允许**向灰度成员发布**另一个版本**：
  `POST /config-versions/<vid>/publish` 与 `POST /runtime-groups/<gid>/publish` 返回
  **409 `CANARY_ACTIVE_FOR_GROUP`**（`details` 带 `canary_id` / `group_id` / 冲突
  `runtime_ids`），版本保持 `validated`、成员 `desired` 不变。要么先推进完成灰度，
  要么 `abort` 后再发布 —— 这是刻意的 fail-closed：否则活跃期发布会把配置推给全部未确认
  成员、并让之后的 `advance` 空等到 `MEMBER_APPLY_TIMEOUT`。
- 发布（扇出 desired）→ 建灰度之间仍有秒级窗口（控制面 tick）；需要「一台都不预热」
  时按上面顺序操作并在灰度里确认试点，或直接用灰度接口承载首次下发。


---

## 3. 日志

| 组件 | 位置 | 说明 |
|---|---|---|
| Console | 容器 stdout/stderr（`docker logs`） | uvicorn access log + 应用日志（`FA_LOG_LEVEL`） |
| Runtime | 容器 stdout/stderr | 控制通道、配置应用、执行错误 |
| Node | 容器 stdout/stderr | 动作执行、拒绝原因 |
| 审计事件 | **数据库** `fa_audit_events` | 登录、配置发布、密钥 reveal、Operation、备份等，追加式（不可改） |
| 备份记录 | 数据库 `fa_backups` | 每次备份的文件路径、校验和、状态，以及方言元数据（`db_dialect` / `backup_format` / `server_version`） |

生产建议接集中日志：

```bash
docker-compose -f deploy/docker-compose.yml logs -f --tail=100 console
docker logs -f flash-agent-runtime-1
docker logs -f flash-agent-node-a
```

审计查询与导出：

```bash
# 查询最近审计
curl -s -b /tmp/fa.cookies "http://127.0.0.1:18000/api/v1/audit-events?page_size=20"

# 导出（脱敏 + 哈希链；JSON 或 CSV）
curl -s -b /tmp/fa.cookies "http://127.0.0.1:18000/api/v1/audit-events/export?format=json" -o audit.json
curl -s -b /tmp/fa.cookies "http://127.0.0.1:18000/api/v1/audit-events/export.csv" -o audit.csv
```

实测审计动作示例：

```json
[{"action":"backup.create","outcome":"success","target_type":"backup"},
 {"action":"provider.preset.create","outcome":"success","target_type":"provider_preset"},
 {"action":"secret.reveal","outcome":"success","target_type":"secret"},
 {"action":"secret.create","outcome":"success","target_type":"secret"},
 {"action":"auth.login","outcome":"success","target_type":"user"}]
```

日志里**不会**出现明文密钥：`reveal` 只记录"发生了 reveal"（name + key_version）。

---

## 4. 监控指标

| 来源 | 端点 | 内容 |
|---|---|---|
| Console 存活 | `GET /health` | 200 = 进程活着 |
| Console 就绪 | `GET /ready` | 200 = 可接流量；503 = migrating / storage_full / unavailable |
| Runtime 遥测 | `GET /api/v1/runtimes/{id}/metrics` | 聚合指标（按 `FA_METRICS_BUCKET_SECONDS` 分桶） |
| 指标存储统计 | `GET /api/v1/maintenance/metrics` | 样本数、最老/最新桶、保留天数 |
| Runtime 状态 | `GET /api/v1/runtimes/{id}/state` | 在线、applied/desired/last_good、drift |
| 配置漂移 | `GET /api/v1/config-drift` | 全量漂移列表 |
| 升级就绪 | `GET /api/v1/runtimes/{id}/upgrade-readiness` | blocker 列表（如企微能力缺失） |
| Node 状态 | `GET /api/v1/nodes` | online 数、每个 Node 承载 Runtime 数 |

实测指标存储统计：

```json
{"samples":1,"oldest_bucket":"2026-11-20T01:30:00Z","newest_bucket":"2026-11-20T01:30:00Z","retention_days":30}
```

建议告警规则（最小集）：

| 告警 | 条件 |
|---|---|
| Console 不就绪 | `/ready` 连续 3 次非 200 |
| 设备离线 | 某 Runtime/Node `status != online` 持续 > 5 分钟 |
| 配置漂移 | `/config-drift` 条目 > 0 持续 > 10 分钟 |
| 磁盘水位 | `postgres-data` 所在盘剩余 < 2 × `FA_MIN_FREE_DISK_BYTES`，或 `/ready` 的 `storage.low_space=true` |
| 备份失败 | 最近一次备份 `status != succeeded`（`fa_backups`） |
| 表膨胀 | `/ready` 的 `storage.bloat_warning=true`（死元组占比 > `FA_PG_BLOAT_WARN_RATIO`） |
| 登录爆破 | `auth.login` outcome=failure 突增，或出现 `RATE_LIMITED` |

清理指标（保留期内的数据不会自动删，需显式触发）：

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/maintenance/metrics:purge \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" -d '{"older_than_days":30}'
```

---

## 5. 磁盘满 fail-closed 行为（PostgreSQL）

原则没变：**宁可拒绝写入，也不谎报成功**。但 v1.1 的兜底位置从 Console 的写前预检挪到了
**PG 服务器**：Console 不再有「写闸」，FA_MIN_FREE_DISK_* 在 PG 下只是**告警/就绪阈值**，
真正拒绝写入的是 PostgreSQL 返回 SQLSTATE `53100`。

| 场景 | 行为 |
|---|---|
| PG 返回 `53100 disk_full` / `53200 out_of_memory` | `507 STORAGE_FULL`，`details.retryable=false`，消息「磁盘已满，本次写入未生效（fail-closed）」——该事务整体回滚，**没有半条记录** |
| `53300 too_many_connections` / `55P03 lock_not_available` / `57014 query_canceled` | `503 DB_BUSY` + `Retry-After: 1`（可重试，事务已回滚） |
| `57P03` / `08xxx`（连接被拒/启动中/网络断） | `503 DB_UNAVAILABLE` + `Retry-After: 5` |
| `40001` / `40P01` | 服务端有界重试（`console/db/retry.py`，含首次最多 3 次）；耗尽后 `503 DB_BUSY`「并发冲突（重试已耗尽）」 |
| 在线备份时磁盘满 | `pg_dump` 非 0 退出 → `500 BACKUP_FAILED`，`.partial-*` 已删除（**不留半截归档**）；PG 下没有"备份前空间闸门"，因为容量预检只告警 |
| 磁盘满时的读请求 / `/health` | 正常工作（便于导出与排障） |
| 磁盘满时的 `/ready` | **仍可能返回 200**：PG profile 的 `capacity()` 里 `writable` 恒为 `true`，只把余量不足体现在 `storage.low_space=true`、`storage.guard="warning-only"` —— 磁盘满不是靠探针摘流量，而是靠 507 兜底；请对 `storage.low_space` 单独告警 |

阈值与历史语义（别混）：

| 变量 | 默认 | v1.1（PG）语义 | v1.0（SQLite）语义 |
|---|---|---|---|
| `FA_MIN_FREE_DISK_BYTES` | 50 MiB | `/ready` 里 `storage.min_free_bytes`（与 `free_bytes` 比较得 `low_space`）；**只告警**，不阻断写入 | `/ready` 就绪判断 + 备份前空间闸门 |
| `FA_MIN_FREE_DISK_MB` | 64 MiB | 仅作为容量快照的默认告警线（`min_free_probe_default()`）；不阻断写入 | 写请求前的空间预检（不足即 507） |
| `FA_STORAGE_GUARD_ENABLED` | `true` | 只影响 `/ready` 里 `storage.guard_enabled` 字段；PG 的 `writable` 恒为 true，**关掉它也不会"放开写闸"**（本来就没有写闸） | 控制写前空间预检开关 |

处置步骤：

```bash
# 1) 看 PG 数据盘（数据卷必须在本地盘）与备份盘
docker exec flash-agent-postgres-1 df -hT /var/lib/postgresql/data
docker exec flash-agent-console-1 df -hT /data

# 2) 清旧备份产物（保留 7 天；只是 .dump，不动 PG 数据）
find /var/lib/docker/volumes/flash-agent_console-data/_data/backups -name '*.dump' -mtime +7 -delete

# 3) 看库大小与膨胀，必要时 VACUUM（不要随手 VACUUM FULL，它会长时间持排他锁）
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "SELECT pg_size_pretty(pg_database_size(current_database())) AS db_size;"

# 4) 重新发起被拒绝的写操作：PG 侧事务已回滚，空间恢复后下一次请求即成功，无需重启 Console
```

> `507` 是「这次写入没生效」的确定信号，可以安全重试；`503 DB_BUSY/DB_UNAVAILABLE` 按
> `Retry-After` 退避重试即可，不要把它们当成数据不一致。

---

## 6. Console 重启后的状态抖动（预期行为）

- 设备在线表（`ControlHub`）与 Operation 派发队列**保存在 Console 进程内存**；
- 重启后：所有设备先显示 `offline`，直到心跳/重连把它们刷回 `online`
  （默认 15s 心跳、45s 离线阈值 ⇒ 最坏 ~45s 抖动）；
- 重启前已下发但未收到 `OPERATION_ACK` 的 Operation 会停在 `unknown` / `reconcile_required`，
  **不会自动重放**（避免重复执行非幂等操作），需人工 `POST /api/v1/operations/{id}/reconcile`；
- Runtime 侧不受影响：`config.json` 里的 `applied` / `last_good` 与 Session 都在持久卷上，
  断连期间继续用 `last_good` 提供服务。

实测时间线（Console 容器重建，每 5s 采样）：

```
01:31:07  重建开始
01:31:24  node-a=online node-b=offline rt-1=online rt-2=offline rt-3=online
01:31:30  node-a=offline node-b=offline rt-1=offline rt-2=offline rt-3=online
01:31:41  node-a=online node-b=offline rt-1=online rt-2=online rt-3=online
01:32:06  node-a=online node-b=online rt-1=online rt-2=online rt-3=online   ← 59 秒全部恢复
```

**排障建议**：Console 重启后先等一轮心跳（≤45s）再判断设备状态，不要把"重启后立刻全绿"当健康标准。

---

## 7. 已知行为差异（实测记录，交付前请知悉）

| 现象 | 实测 | 说明 |
|---|---|---|
| `config:apply` 的 Operation 状态 | 返回 `202 accepted`；Runtime 侧配置**已成功应用**（`applied=v2`、`reconcile_status=in_sync`），但该 Operation 记录结束时显示 `failed / phase=failed`（"控制面处理失败"） | **判断配置是否生效请用 `GET /runtimes/{id}/state` 与 `config:diff`**，不要只看 Operation 状态。该不一致本次仅观测到一次，未定位根因，已记入遗留项 |
| `upgrade` 在 Node 未配 Docker API 时 | Operation `failed / phase=rejected`，消息"Node 拒绝执行：容器后端不支持归属 Label 校验"；备份已提前完成 | 属预期 fail-closed；按 04 章配 TLS Docker API |
| 演练脚本在容器内直接运行 | v1.0（SQLite）会失败 `no such table: fa_roles` | **已不适用**：v1.1 演练只支持 `--dialect postgres`，且自建临时库，见 §1.5 |

---

## 8. 连接数与容量（PostgreSQL）

### 8.1 连接池 ↔ `max_connections`

Console 每个进程持有 SQLAlchemy 连接池；上限 = `pool_size + max_overflow`，参数是
**`FA_DB_POOL_SIZE` / `FA_DB_MAX_OVERFLOW` / `FA_DB_POOL_TIMEOUT`**（默认 16 / 24 / 30 秒，
见 `console/db/dialect/postgres.py`；注意**不是** `FA_PG_POOL_*`）。连接带
`application_name=flashagent-console`，便于在 `pg_stat_activity` 里区分。

关系：`max_connections` 必须 ≥ `Console 进程数 × (pool_size + max_overflow)` + 备份/演练/监控的
余量。compose 里 PG 以 `-c max_connections=100` 启动（`deploy/docker-compose.yml`），
池上限 16+24=40，单 Console 拓扑下余量充足；**一旦外部 PG 的 `max_connections` 调小，或
Console 起多副本，先算这笔账**。

```bash
# 当前连接数 / 上限 / 按应用名与状态分布
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT current_setting('max_connections')::int AS max_conn,
       (SELECT count(*) FROM pg_stat_activity
         WHERE datname = current_database()) AS db_conn;"
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT application_name, state, count(*)
FROM pg_stat_activity WHERE datname = current_database()
GROUP BY 1,2 ORDER BY 3 DESC;"
```

连接数打满时 PG 返回 `53300 too_many_connections` → API `503 DB_BUSY`；若 Console 侧池
等待超时（`pool_timeout`），请求同样以 503 结束。排查顺序：先看是不是连接泄漏
（`state='idle in transaction'` 长时间不结束），再看是不是 `max_connections` 定得太小。

### 8.2 长事务与锁

连接级超时由 Console 在**建立连接时**设置（毫秒，可覆盖）：

| 变量 | 默认 | 作用 |
|---|---|---|
| `FA_PG_STATEMENT_TIMEOUT_MS` | 30000 | 单条语句超时 → `57014` → `503 DB_BUSY` |
| `FA_PG_IDLE_TX_TIMEOUT_MS` | 60000 | 空闲事务超时，自动杀掉「开了事务不干活」的会话 |
| `FA_PG_LOCK_TIMEOUT_MS` | 10000 | 等锁超时 → `55P03` → `503 DB_BUSY` |
| `FA_PG_CONNECT_TIMEOUT` | 10（秒） | 建连超时 |

```bash
# 超过 5 分钟的活跃/空闲事务（长事务会挡住 autovacuum、撑大膨胀）
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT pid, application_name, state,
       now() - xact_start AS xact_age, left(query, 60) AS query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL AND now() - xact_start > interval '5 minutes'
ORDER BY xact_age DESC;"

# 等锁的会话与被谁挡住
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT pid, wait_event_type, wait_event, pg_blocking_pids(pid) AS blocked_by,
       left(query, 60) AS query
FROM pg_stat_activity WHERE wait_event_type = 'Lock';"
```

处置：优先让业务侧结束事务（不要随手 `pg_terminate_backend`，会强拆应用连接）；确认是残留
会话（例如升级时被 SIGKILL 的旧容器）再终止：
`SELECT pg_terminate_backend(<pid>);`。

### 8.3 autovacuum 与膨胀

`/ready` 的 `storage` 块里有膨胀估算（`pg_stat_user_tables` 死元组占比，**估算而非精确测量**）：
`dead_tuple_ratio`、`bloat_warning`（阈值 `FA_PG_BLOAT_WARN_RATIO`，默认 0.2）、
`top_bloat_tables`。它**只告警，不阻断写入**。

```bash
# 手工看死元组最多的表
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent -c "
SELECT relname, n_live_tup, n_dead_tup, last_autovacuum
FROM pg_stat_user_tables ORDER BY n_dead_tup DESC LIMIT 10;"

# 针对单表回收（普通 VACUUM 不阻塞读写；VACUUM FULL 会持排他锁，维护窗再做）
docker exec -it flash-agent-postgres-1 psql -U flashagent -d flashagent \
  -c "VACUUM (ANALYZE, VERBOSE) fa_audit_events;"
```

判读：`bloat_warning=true` 且 `top_bloat_tables` 长期集中在 `fa_audit_events` /
`fa_metric_samples` 这类追加写入表，通常是 autovacuum 跟不上写入速度或长事务阻塞清理——
先查 §8.2 的长事务，再考虑调 `autovacuum_vacuum_scale_factor` 或维护窗内 `VACUUM FULL`。

---

## 9. 容器自动重启策略（D4 / v1.1.1）

`deploy/docker-compose.yml` 的**每个服务**（`postgres` / `console` / `mock-llm` / `mock-mcp` /
`runtime` / `node`）都声明了：

```yaml
restart: unless-stopped
```

语义与运维含义：

- 宿主重启 → Docker daemon 启动后自动拉起全部服务（依赖顺序仍由 `depends_on` 的健康条件保证）；
- 容器异常退出（OOM / 崩溃 / 被 SIGKILL）→ 自动重启，不必人工介入；
- **人工 `docker stop` / `docker compose stop` 的容器不会被自动拉起**（这正是 `unless-stopped`
  与 `always` 的差别：需要停就真的停住，不会在人工停服后排障时又被拉起来）。

注意与「升级/回滚」的关系：升级/回滚走管理面（Operation）而不是 compose，因此容器的
`restart` 策略不会让旧代容器回魂；但**不要**用 `docker kill` 交接升级，见 §2.5 的优雅停止规程。

验证：

```bash
docker inspect -f '{{.Name}} {{.HostConfig.RestartPolicy.Name}}' \
  flash-agent-console-1 flash-agent-postgres-1 flash-agent-runtime-1
# 期望每行结尾都是 unless-stopped
```

---

## 代码依据

- 备份/恢复/校验：`console/db/backup.py`、`console/services/backup_service.py`、`console/api/routes/ops.py`
- 演练脚本：`scripts/backup_restore_drill.py`
- Operation 状态机/参数白名单/镜像校验：`console/services/operation_service.py`、`shared/protocols/images.py`
- 升级失败与回滚：`node/supervisor.py`（phase 常量）、`node/backends.py`
- 控制面调度与超时对账：`console/control/plane.py`
- PG 方言/预检/容量与膨胀：`console/db/dialect/postgres.py`（`verify_startup` / `capacity` / `map_db_error`）
- 错误码 → HTTP 映射与有界重试：`console/db/errors.py`、`console/api/errors.py`、`console/db/retry.py`
- 容量阈值（PG 下仅告警）：`console/db/storage.py`、`console/config.py`（`min_free_disk_bytes`）
- 热库存储类型守卫 / 写闸预算（**v1.0 / SQLite 专属**，v1.1 已不参与启动）：`console/db/fsguard.py`、`console/db/base.py`（`FA_WRITE_GATE_TIMEOUT_MS`）
- 审计导出：`console/services/audit_service.py`、`console/api/routes/governance.py`
