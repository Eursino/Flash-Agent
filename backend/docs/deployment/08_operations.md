# 08 · 运维手册（备份 / 升级 / 日志 / 监控 / 磁盘满）

---

## 1. 备份

### 1.1 在线备份 API（推荐）

SQLite 用 **Online Backup API**，WAL 活跃时也能拿到一致快照，不需要停机。

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/backups \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

实测 201 响应：

```json
{"id":"77595f77-0398-4c75-8a78-8d92bfaabdab",
 "file_path":"/data/backups/flash_agent_console-20261120T013252Z-71c7fe53.db",
 "status":"succeeded",
 "size_bytes":634880,
 "checksum":"b3cc2a387565d5b29f15ccf578237a1441478c49db499ae4792c3a4f11b7c9b2",
 "started_at":"2026-11-20T01:32:52.390958Z",
 "completed_at":"2026-11-20T01:32:52.405588Z"}
```

文件名格式：`flash_agent_console-<UTC时间戳>-<随机短码>.db`。

### 1.2 校验

```bash
curl -s -b /tmp/fa.cookies \
  http://127.0.0.1:18000/api/v1/backups/77595f77-0398-4c75-8a78-8d92bfaabdab/verify
```

实测：

```json
{"integrity":"ok",
 "foreign_key_violations":0,
 "tables":["fa_audit_events","fa_backups","fa_canary_releases","fa_channels",
           "fa_config_assignments","fa_config_templates","fa_config_versions",
           "fa_control_messages","fa_device_credentials","fa_enrollment_tokens",
           "fa_mcp_servers","fa_metric_samples","fa_nodes","fa_operation_events",
           "fa_operations","fa_profile_artifacts","fa_profiles","fa_provider_presets",
           "fa_roles","fa_runtime_group_members","fa_runtime_groups","fa_runtimes",
           "fa_secret_bindings","fa_secrets","fa_test_runs","fa_user_roles",
           "fa_user_sessions","fa_users"]}
```

判据：`integrity=ok`、`foreign_key_violations=0`、表数量 28。

### 1.3 备份策略建议

| 项 | 建议 |
|---|---|
| 频率 | 变更前（升级会自动备份）+ 每日定时 |
| 保留 | 本地 7 天；异地 30 天 |
| 异地 | `rsync /data/backups/ backup-host:/fa-backups/`（**同卷不算备份**） |
| 恢复演练 | 每季度按 §1.5 跑一次 |

定时任务示例（宿主机 crontab）：

```cron
0 3 * * * /opt/flash-agent/bin/backup.sh >> /opt/flash-agent/logs/backup.log 2>&1
```

`backup.sh` 里用服务账号的会话 Cookie 调 API（或用带权限的专用账号），失败要告警。

### 1.4 恢复（就地）

1. **停止 Console**（避免连接池持有即将被替换的文件句柄）
2. 用备份恢复（自动保留 `.pre-restore` 安全副本）
3. 启动 Console，检查 `/ready`
4. 抽查数据

```bash
docker stop flash-agent-console-1

docker run --rm -v flash-agent_console-data:/data --entrypoint python \
  flash-agent-console:0.1.0 -c "
from console.db.backup import restore_backup
print(restore_backup('/data/backups/<file>.db', '/data/flash_agent_console.db'))"

docker start flash-agent-console-1
curl -s http://127.0.0.1:18000/ready
```

> **必须重启进程**：旧连接持有失效文件句柄，不重启会报 `disk I/O error`。
> 这一步在演练脚本里被显式验证过（见 §1.5）。

### 1.5 备份/恢复演练（17 项断言，实测通过）

```bash
# 注意：容器内已设置 FA_DATABASE_URL 时必须先清掉，否则 alembic 会去迁移主库而不是演练库
docker exec flash-agent-console-1 env -u FA_DATABASE_URL \
  python scripts/backup_restore_drill.py \
  --workdir /tmp/fa-drill --report /tmp/drill.json
```

实测输出（17/17 PASS）：

```
[PASS] 迁移到 head 后表齐全（>= 26 张 fa_ 表）
[PASS] 引导后存在管理员账号
[PASS] 在线备份文件已生成
[PASS] 备份 integrity_check = ok
[PASS] 备份表数量与源库一致
[PASS] 备份后变更已写入（用户数 +1）
[PASS] 恢复后 integrity_check = ok
[PASS] 恢复后外键无违规
[PASS] 恢复后 .pre-restore 安全副本存在
[PASS] 恢复后回到备份时点（用户数回退）
[PASS] 恢复后新增用户消失
[PASS] 恢复后恢复 WAL 模式
[PASS] 恢复后管理员仍可查询
[PASS] 空机器：备份可独立校验通过
[PASS] 空机器：表数量与源库一致
[PASS] 空机器：可直接启动（表齐全 + 可读）
[PASS] 恢复后每张表行数与备份完全一致
{"passed": true, "workdir": "/tmp/fa-drill2"}
```

> **已知脚本坑（实测量到）**：直接 `docker exec ... python scripts/backup_restore_drill.py` 会失败：
> ```
> [FAIL] 演练未抛异常 → OperationalError: no such table: fa_roles
> ```
> 原因是 `console/migrations/env.py` 优先读环境变量 `FA_DATABASE_URL`，容器里它指向**主库**，
> 于是迁移跑在主库上（已是 head，无操作），演练用的新库没有任何表。
> 用 `env -u FA_DATABASE_URL` 解除该变量即可（上面命令已包含）。

### 1.6 空机器恢复（灾难恢复）

```bash
# 新机器：先起 console（空卷）→ 停 → 覆盖库 → 再起
docker-compose -f deploy/docker-compose.yml up -d console
docker-compose -f deploy/docker-compose.yml stop console
docker run --rm -v flash-agent_console-data:/data -v /opt/fa-backups:/backup \
  --entrypoint cp flash-agent-console:0.1.0 \
  /backup/<file>.db /data/flash_agent_console.db
docker-compose -f deploy/docker-compose.yml start console
curl -s http://127.0.0.1:18000/ready     # 应为 status=ok, table_count=28
```

备份文件本身是完整库（含 schema 与 `alembic_version`），**不需要先跑迁移**。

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

Console 是唯一写入者，还带**进程内写闸**和**启动期存储守卫**。升级 = 换镜像重建，但
**必须先优雅停止旧容器，再启动新容器**。

> 禁止在**正在运行**的 Console 上直接 `docker-compose up -d`（配置/镜像变更会触发
> recreate，等于 SIGKILL 掉旧容器）或 `docker restart` 换镜像：旧容器可能在迁移/提交
> 数据库时被杀，留下**卡死的写闸**与半截 WAL，新容器随后报 `database is locked` /
> `write gate timeout`，表现为"升级后 Console 一直不健康、L1~L4 全超时"。
> 2026-11-21 测试服务器事故（NFS 热库 + 写闸预算击穿）的复盘见 02 章 §4.1。

#### 2.5.1 升级前检查（每次都要做）

```bash
# 1) 备份（在线备份 API；产物可以落 NFS/对象存储，热库不行）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/backups \
  -H "X-CSRF-Token: $CSRF" -H 'Origin: http://localhost:5173'

# 2) 热库必须在本地盘（输出 OK 才继续；ERROR 说明 /data 挂在 NFS，先按 02 章 §4 挪本地盘）
#    注意：变量必须在**容器内**展开。写成 docker exec … "$FA_DATABASE_URL" 会由宿主机
#    先展开（宿主机没有这个变量）→ 传空串 → 旧版只打 SKIP 且 exit 0，等于什么都没查。
#    v1.1 方言口径：本步只对 SQLite 部署有意义（fsguard 仅 SQLite）；PG 发布基线下
#    跳过 fsguard，等价自查是第 3) 步的 /ready 与启动日志 storage_profile=postgresql
#    （见 02 章 §4「方言口径」）。
docker exec flash-agent-console-1 sh -c \
  'python -m console.db.fsguard --database-url "$FA_DATABASE_URL"'
# 期望两行：
#   [fsguard] 校验 URL=sqlite:////data/flash_agent_console.db
#   [fsguard] OK 热库路径=/data/flash_agent_console.db 文件系统=XFS (f_type=0x58465342)
# 判读（SKIP ≠ 通过）：
#   OK    → 通过（URL 取到了，且目录在本地盘），继续；
#   SKIP  → 未通过：URL 指向内存库（:memory:/mode=memory）。生产必须是文件库，修正后重跑；
#   ERROR → 未通过（exit 1）：URL 为空/非法，或确实是网络盘 → 先按 02 章 §4 处理。
# 三条硬指标证明"自查真的执行了"：① 有 `校验 URL=` 且不是 `<空>`；② 有 OK/SKIP/ERROR；
# ③ `热库路径=` 与 compose 的 /data 一致、`文件系统=` 是本地盘（详见 02 章 §4.2）。

# 3) 记录回滚基线：当前镜像 tag/digest 与 /ready 输出
docker inspect --format '{{.Config.Image}} {{.Image}}' flash-agent-console-1
curl -s http://127.0.0.1:18000/ready

# 4) 确认窗口内没有正在执行的 Operation / 备份任务
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/operations

# 5) 确认 /data 挂载**真的生效**（守卫只如实报告它看到的文件系统，不会替你判断"本该是 NFS"）
docker inspect --format '{{range .Mounts}}{{.Type}} {{.Source}} -> {{.Destination}}{{"\n"}}{{end}}' \
  flash-agent-console-1
docker exec flash-agent-console-1 df -hT /data
# 期望：/data 的类型与上一步 df 输出一致，且**不是** nfs4/cifs/fuse.sshfs。
# 注意：在"工作区本身挂在 NFS 上"的机器上把 NFS 子目录 bind 进容器，docker daemon 可能
# 静默换成它自己磁盘上的空目录（容器内 df 显示 xfs/ext4）——所以这一步要看容器内 df，
# 不要只看 compose 的 volumes 写法。
```

#### 2.5.2 标准升级步骤（优雅停止 → 起新容器）

```bash
# 1) 先优雅停止（-t 90：给写事务提交/WAL checkpoint/生命周期钩子留足时间）
docker stop -t 90 flash-agent-console-1
docker ps -a --filter name=console     # 确认状态是 Exited，而不是 Restarting

# 2) 换镜像（compose 里改 image tag 或重新 build）；此时容器已停，
#    up -d 是"启动新容器"，不是"强杀正在跑的容器"
docker-compose -f deploy/docker-compose.yml up -d --no-deps console

# 3) 验证（entrypoint 会先做存储检测，再 alembic 迁移）
docker logs --tail 50 flash-agent-console-1 | grep -E "fsguard|迁移完成|startup complete"
curl -s http://127.0.0.1:18000/ready
```

等待 `/ready` 返回 `200` 且 `user_version` / `table_count` 符合预期（02 章 §6）才算完成。
`/ready` 一直 503 `migrating` 说明迁移没跑完，按 09 章 §2.2 处理，不要反复 `restart`。

4) **全栈一致性**：`--no-deps console` 不会重建 mock-llm / mock-mcp（它们与 console 共用
`Dockerfile.console` 但算独立服务/独立构建，不在依赖链上），**必须**按 §2.5.5 单独
`up -d mock-mcp mock-llm` 并做 `docker ps` + digest 一致性核对；否则会出现"console 是新版、
mock 是旧版"的隐性不一致。

**禁止清单：**

| 禁止做法 | 真实后果 |
|---|---|
| 在运行中的 Console 上 `docker-compose up -d`（触发 recreate） | 旧容器被 SIGKILL；可能丢写、留半截 WAL，新容器 `database is locked` |
| `docker restart` 换镜像 / `--force-recreate` | 没有优雅停止窗口，同上 |
| 升级同时把 `FA_DATABASE_URL` 改到新路径 | 新库是空的，旧数据"消失"；先按 2.5.3 迁移数据 |
| 升级前不备份就赌"迁移只加不删" | 回滚代码不回滚 schema，恢复只能靠备份 |

#### 2.5.3 数据库迁移 / 拷贝（含把热库从 NFS 挪到本地盘）

**先停服，再拷库**，二选一：

```bash
# 方案 A：停服后整目录拷贝"三件套"（.db + -wal + -shm 必须一起拷）
docker stop -t 90 flash-agent-console-1
cp -a /旧卷/flash_agent_console.db      /本地盘/flash_agent_console.db
cp -a /旧卷/flash_agent_console.db-wal  /本地盘/flash_agent_console.db-wal
cp -a /旧卷/flash_agent_console.db-shm  /本地盘/flash_agent_console.db-shm

# 方案 B：停服后先把 WAL 归零，再只拷 .db
sqlite3 /旧卷/flash_agent_console.db 'PRAGMA wal_checkpoint(TRUNCATE);'
cp -a /旧卷/flash_agent_console.db /本地盘/flash_agent_console.db
```

规则：

1. **禁止热拷 NFS 上的活 WAL**：服务在跑时拷 `.db`，或只拷 `.db` 不带 `-wal`/`-shm`，
   拿到的都不是一致快照 —— 恢复后表现为数据回退甚至库损坏。
2. 迁移/恢复后先校验再起服务：
   `PRAGMA integrity_check`（期望 `ok`）、`user_version`、`table_count`（02 章 §6）。
3. **热库（含 `-wal`/`-shm`）永远放本地盘**；备份目标可以是 NFS/对象存储
   （在线备份 API 的产物是普通文件快照，见本章 §1）。
4. 新版本启动时会用 `console.db.fsguard` 再拦一次：热库在 NFS/SMB/FUSE 上直接拒绝启动
   （02 章 §4.1），属预期行为，不要用 `FA_DB_FS_GUARD_ENABLED=0` 绕过。

#### 2.5.4 回滚

```bash
# 同一套"先停再起"：先优雅停止，再换回旧镜像
docker stop -t 90 flash-agent-console-1
# compose 里改回旧 image tag（或 docker tag 回旧镜像）
docker-compose -f deploy/docker-compose.yml up -d --no-deps console
curl -s http://127.0.0.1:18000/ready
```

**回滚 Console 代码不会自动回滚 schema**：迁移大多只加不删，但不要赌。回滚后核对
`/ready` 的 `user_version` / `table_count` 是否与 2.5.1 记录的基线一致；不一致就用备份恢复
（本章 §1.4 / §1.6），不要手工改 schema。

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
`sys.path[0]=/app/scripts`（不含 `/app`），首次 `from console.*`（迁移前的 fsguard 检测）
会 `ModuleNotFoundError: No module named 'console'`。当时的临时绕过是给 console 容器加：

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
2. 删除后用反馈里的原始命令自证一次（不带 `PYTHONPATH`，期望 `container_exit=0`）：
   ```bash
   docker run --rm --entrypoint sh flash-agent-console:<新tag> -c \
     'cd /app && python scripts/migrate_and_bootstrap.py --database-url sqlite:////tmp/t.db \
      --admin-username admin --admin-password "$FA_BOOTSTRAP_ADMIN_PASSWORD"'
   ```
   （口令走环境变量/密管注入；文档与测试里都不再保留曾用于 live 验收的口令字面量 ——
   快审 MINOR-02。）

补充（快审 INFO-01）：`deploy/entrypoint-console.sh` 现在开头会 `cd` 到仓库根，
因此 `python -m console.db.fsguard` 不再依赖 `docker run -w` 指定的工作目录；
`docker run -w /` 或从别处 `sh /app/deploy/entrypoint-console.sh` 都能正常启动。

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
| 备份记录 | 数据库 `fa_backups` | 每次备份的文件路径、校验和、状态 |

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
| 磁盘水位 | 剩余 < 2 × `FA_MIN_FREE_DISK_BYTES` |
| 备份失败 | 最近一次备份 `status != succeeded` |
| 登录爆破 | `auth.login` outcome=failure 突增，或出现 `RATE_LIMITED` |

清理指标（保留期内的数据不会自动删，需显式触发）：

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/maintenance/metrics:purge \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" -d '{"older_than_days":30}'
```

---

## 5. 磁盘满 fail-closed 行为

原则：**宁可拒绝写入，也不写坏库 / 不谎报成功**。

| 场景 | 行为 |
|---|---|
| 写请求前空间不足 | `507 STORAGE_FULL`，`details.retryable=false`，不落任何数据 |
| 运行期 SQLite 报 `disk is full` | 映射为 `507 STORAGE_FULL`，明确"本次写入未生效" |
| `database is locked` | `503 DB_BUSY` + `Retry-After: 1`（可重试，事务已回滚） |
| 在线备份空间不足 | 备份不创建，`507 STORAGE_FULL`（不留半截文件） |
| 磁盘满时的读请求 / `/health` | 正常工作（便于导出与排障） |
| 磁盘满时的 `/ready` | `503`，`status=storage_full`（编排器摘流量） |

两个阈值别混：

| 变量 | 默认 | 用在哪 |
|---|---|---|
| `FA_MIN_FREE_DISK_BYTES` | 50 MiB | `/ready` 就绪判断、备份前空间闸门 |
| `FA_MIN_FREE_DISK_MB` | 64 MiB | 写请求前的空间预检 |

处置步骤：

```bash
df -h /var/lib/docker
# 1) 清理旧备份（保留最近 7 天）
find /var/lib/docker/volumes/flash-agent_console-data/_data/backups -name '*.db' -mtime +7 -delete
# 2) 确认空间
df -h /var/lib/docker
# 3) 重新发起被拒绝的写操作（预检通过后自动恢复，无需重启）
```

仅排障时可临时 `FA_STORAGE_GUARD_ENABLED=false` 关闭预检（**不推荐**，会写坏库）。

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
| 演练脚本在容器内直接运行 | 失败 `no such table: fa_roles` | 用 `env -u FA_DATABASE_URL`（§1.5） |

---

## 代码依据

- 备份/恢复/校验：`console/db/backup.py`、`console/services/backup_service.py`、`console/api/routes/ops.py`
- 演练脚本：`scripts/backup_restore_drill.py`
- Operation 状态机/参数白名单/镜像校验：`console/services/operation_service.py`、`shared/protocols/images.py`
- 升级失败与回滚：`node/supervisor.py`（phase 常量）、`node/backends.py`
- 控制面调度与超时对账：`console/control/plane.py`
- 磁盘保护：`console/db/storage.py`、`console/config.py`
- 热库存储类型守卫 / 写闸预算：`console/db/fsguard.py`、`console/db/base.py`（`FA_WRITE_GATE_TIMEOUT_MS`）
- 审计导出：`console/services/audit_service.py`、`console/api/routes/governance.py`
