# FlashAgent 部署 / 备份 / 恢复手册（C-05）

本手册面向「新环境从零复现」：按顺序执行即可得到一套可用的 Console + Runtime + Node
（开发期全部使用 Mock LLM / Mock MCP，**禁止接入真实外部模型与企微**）。

- 需求基线：`FA-PRD-SRS-001 v1.0`（§8 部署与运维、§9 安全、§12 镜像规范）
- 代码仓库：`backend/flash-agent-backend`（本文所有相对路径均以该目录为根）
- 数据库：SQLite（WAL，单写入者），迁移由 Alembic 管理

---

## 1. 组成与端口

| 服务 | 镜像 | 容器端口 | 开发端口（compose） | 职责 |
|---|---|---|---|---|
| console | `flash-agent-console` | 8000 | 18000 | 管理面 API（FastAPI）、SQLite、WSS 控制面 |
| mock-llm | 复用 console 镜像 | 8090 | 18090 | OpenAI 兼容 Mock（text/tool/rogue/error/timeout 场景） |
| mock-mcp | 复用 console 镜像 | 8091 | 18091 | MCP Mock（只读 + 写工具、审批/授权校验） |
| runtime | `flash-agent-runtime` | 8080 | 18080 | flash 执行内核、本地 Session、控制客户端 |
| node | `flash-agent-node` | 8092 | 18092 | Supervisor（restart/start/stop/recreate/upgrade/rollback） |

安全基线（三镜像一致）：非 root（uid/gid 10001）、`cap_drop: ALL`、
`no-new-privileges: true`；Runtime 仅挂载 `/data`、`/workspace`，**不挂载 docker.sock**；
Node 通过 `FA_NODE_DOCKER_API`（Docker API over TCP）操作容器，未配置时明确拒绝容器动作。
Docker API 走 mTLS 时，compose 的 `node` 服务已透传 `FA_NODE_DOCKER_TLS_CA/CERT/KEY`
并把宿主证书目录（`FA_NODE_DOCKER_TLS_DIR`，默认 `deploy/docker-tls`）只读挂到
`/etc/docker/tls`；材料缺失/损坏时 `GET /ready` 返回 `status=degraded`（不再是静默 healthy）。
完整证书生成、防火墙收敛与验收步骤见 `docs/deployment/04_node_supervisor.md` §4.2–§4.3。

---

## 2. 前置条件

1. Docker 24+（本环境实测 Docker 26.1.4）与 Compose v2。
   - 若宿主机没有 compose 插件：使用独立二进制 `docker-compose`（v2.x，例如 2.40.3），
     命令与 `docker compose` 等价。
2. 数据卷所在磁盘：**本地持久盘**，禁止网络共享盘（SQLite 单写入者约束）。
3. 首次构建镜像需要能访问 Docker Hub 与 PyPI（或内部镜像/包代理）。
   本开发环境 Docker Hub 不可达，因此里程碑验证使用**已构建镜像**启动（见 §3.3）。
4. 生产部署需要 TLS 终止（反向代理）与 `FA_COOKIE_SECURE=true`。

---

## 3. 快速开始（开发环境，全 Mock）

### 3.1 本地进程方式（最快）

```bash
cd backend/flash-agent-backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                     # 至少修改 FA_SESSION_SECRET（>=32 字符）

# 迁移 + 引导管理员（幂等）
.venv/bin/python scripts/migrate_and_bootstrap.py \
  --database-url sqlite:///./var/console.db \
  --admin-username admin --admin-password 'AdminPassw0rd!2026'

# 启动 Console（Mock 服务另开两个终端）
.venv/bin/uvicorn console.main:app --host 0.0.0.0 --port 8000
.venv/bin/uvicorn mocks.mock_llm:app --host 0.0.0.0 --port 8090
.venv/bin/uvicorn mocks.mock_mcp:app --host 0.0.0.0 --port 8091

curl -s http://127.0.0.1:8000/ready | python3 -m json.tool
```

### 3.2 Compose 方式

```bash
cd backend/flash-agent-backend
# docker compose（插件）或 docker-compose（独立二进制）
docker compose -f deploy/docker-compose.yml up -d --build                 # console + mock-llm + mock-mcp
docker compose -f deploy/docker-compose.yml --profile full up -d --build  # 追加 runtime + node
docker compose -f deploy/docker-compose.yml ps
```

Console 容器入口脚本 `deploy/entrypoint-console.sh` 会先执行 `alembic upgrade head`
和幂等引导，再启动 API；迁移失败则容器退出（不会带着半迁移的库对外服务）。

### 3.3 只能使用已构建镜像时（离线/无镜像仓库）

```bash
# 已存在的容器直接启动；等价于 compose up（网络与卷均已存在）
docker start flash-agent-mock-llm-1 flash-agent-mock-mcp-1 flash-agent-console-1
# 完整栈（含 runtime/node）
docker start flash-agent-runtime-1 flash-agent-node-1

# 在 compose 网络内做端到端冒烟（宿主机无法直连容器内端口时使用）
docker cp scripts/compose_smoke.py flash-agent-console-1:/app/smoke.py
docker exec flash-agent-console-1 python /app/smoke.py
```

冒烟脚本会验证：`/health`、`/ready`（WAL/PRAGMA/表数量）、登录、`/me`、
创建在线备份、Mock LLM 非流式与流式（8 帧），任一项失败返回非 0。

> 端口发布绑定在 Docker 宿主机上。若你在**容器内**的 shell 执行，`127.0.0.1:18000`
> 可能无法直连（发布端口属于宿主机命名空间），此时用 `docker exec` 在容器内验证，
> 或从宿主机访问。

### 3.4 首次登录与注册流程

1. 管理员登录：`POST /api/v1/auth/login`（Argon2id + HttpOnly Cookie + CSRF）。
2. 预登记 Node / Runtime：`POST /api/v1/nodes`、`POST /api/v1/runtimes`。
3. 签发一次性 Enrollment Token：`POST /api/v1/nodes/{id}/enrollment`、
   `POST /api/v1/runtimes/{id}/enrollment`。Token 只存 SHA-256，**用后即吊销**，
   重放返回 `409 ENROLLMENT_CONSUMED`（AT-002）。
4. Runtime/Node 进程用该 Token 连接 WSS 控制面完成注册与凭证轮换。

---

## 4. 生产部署

### 4.1 环境变量（关键项）

| 变量 | 说明 | 生产要求 |
|---|---|---|
| `FA_ENV` | `development` / `production` | `production` 会拒绝不安全默认值 |
| `FA_DATABASE_URL` | SQLite URL，如 `sqlite:////data/flash_agent_console.db` | 本地持久卷 |
| `FA_BACKUP_DIR` | 备份目录，与 DB 同一卷 | 建议同卷 + 定期外部备份 |
| `FA_SESSION_SECRET` | 会话签名密钥 | 随机 ≥32 字符，由密管注入 |
| `FA_COOKIE_SECURE` | 强制 Secure Cookie | 必须 `true`（TLS） |
| `FA_ALLOWED_ORIGINS` | 允许的前端 Origin（CSRF/Origin 校验） | 精确域名列表 |
| `FA_BOOTSTRAP_ADMIN_PASSWORD` | 首次引导口令 | 一次性注入，引导后从环境移除 |
| `FA_MIN_FREE_DISK_BYTES` | 写前空间阈值（默认 50 MiB） | 按数据量调大 |
| `FA_STORAGE_GUARD_ENABLED` | 磁盘写前预检开关（默认 true） | 保持 `true` |
| `FA_CONTROL_HEARTBEAT_INTERVAL_SECONDS` / `FA_CONTROL_OFFLINE_THRESHOLD_SECONDS` | 心跳 15s / 离线 45s | 按网络调整 |
| `FA_NODE_DOCKER_API` | Node 的 Docker API over TCP 地址 | 必须显式配置，禁 docker.sock |
| `FA_NODE_DOCKER_TLS_CA` / `_CERT` / `_KEY` | Docker API 客户端证书（mTLS）三件套 | Docker 26 的 `--tls` 要求客户端证书：**必须整套配置**（容器内路径，`client-key.pem` 需 uid 10001 可读）；缺失/损坏时 `/ready` 报 `degraded`、容器动作 503 |
| `FA_NODE_DOCKER_TLS_DIR` | compose 的宿主证书目录（默认 `./docker-tls`） | 只读挂到容器内 `/etc/docker/tls`；目录里只放 ca/client 证书与 client 私钥，**不放 `ca-key.pem`** |
| `FA_RUNNER_MODE` | `flash` / `native` | 未安装 nanobot 时自动回退并标注 |

敏感值只从环境变量/密管读取；仓库中禁止出现真实密钥（`.env` 已在 `.gitignore`）。

### 4.2 迁移与引导（一次性命令，不在 API 启动时自动执行）

```bash
docker exec -it flash-agent-console-1 python scripts/migrate_and_bootstrap.py \
  --database-url "$FA_DATABASE_URL" \
  --admin-username admin --admin-password "$FA_BOOTSTRAP_ADMIN_PASSWORD"
# 输出：roles_created / admin_created / admin 名称
```

当前迁移链：`0001_initial`（DDL 基线 25 表）→ `0002_user_sessions` →
`0003_control_plane` → `0004_m3_resources`（灰度发布表 + 审计触发器 + 指标索引）→
`0005_artifact_status` → `0006_channel_runtime_scope`（Channel 的 Runtime 归属）→
`0007_confirmations`（SEC-007 高风险二次确认凭据 `fa_confirmations`）。
迁移到 head 后共 **29 张业务表**（`/ready` 的 `database.table_count` = 29；
DEF-012 快审 MINOR-04 修正：文档此前停在 0004 / 27 张）。

> **DEF-012 已修复（2026-11-21）**：旧镜像（80ec0fbb 及更早）直接执行本脚本会报
> `ModuleNotFoundError: No module named 'console'`，当时的临时绕过是给容器加
> `PYTHONPATH: /app`。修复后脚本自身会插入仓库根到 `sys.path`，**`PYTHONPATH` 绕过必须删除**
> （长期保留会掩盖同类脚本路径缺陷）。详见 08 章 §2.5.6。
> 另：`--database-url` 现在真正优先于容器内的 `FA_DATABASE_URL`（env.py 的
> `-x db_url` 优先级），因此这条命令在镜像里指向哪个库，迁移就一定落在哪个库。

### 4.3 健康检查

- `GET /health`：存活；`GET /ready`：就绪（PRAGMA、表数量、磁盘空间）。
- `/ready` 在以下情况返回 **503**：迁移未完成（`status=migrating`）、
  磁盘空间低于阈值（`status=storage_full`）。
- Compose healthcheck 已内置；编排器应以 `/ready` 作为接流依据。

---

## 5. 升级 / 回滚（C-04、OPS-004、AT-016）

### 5.1 推荐流程（管理面自动完成备份）

```bash
# 1) 指定目标镜像必须是固定 tag 或 sha256 digest（禁止 latest）
# 2) Console 会在创建 Operation 之前自动执行一次在线备份并校验，backup_id 随命令下发
curl -X POST http://console/api/v1/runtimes/$RUNTIME_ID/operations \
  -H "Idempotency-Key: upgrade-$RUNTIME_ID-$(date +%s)" \
  -H "X-CSRF-Token: $CSRF" -H "Origin: $ORIGIN" \
  -d '{"operation_type":"upgrade","params":{"target_image":"flash-agent-runtime:0.2.0"}}'
```

阶段事件（`GET /api/v1/operations/{id}`）：
`backup_verified → draining → stopping → recreating → health_checking → online`

失败行为：

| 失败点 | 结果 |
|---|---|
| 在线备份失败 | Operation 不创建，返回 507/500（不会半升级） |
| 新容器创建失败 | 立即把旧容器改回原名并启动，阶段 `rolled_back`，`ok=false` |
| 新镜像健康检查失败 | 自动回滚旧镜像/旧容器，`error=upgrade_failed_rolled_back` |
| 回滚后仍不健康 | `error=reconcile_required`，需人工介入（不谎报成功） |

**数据卷始终保留**：重建时原样复制 `HostConfig.Binds`，Operation 详情 `result.volumes`
可核对。紧急情况下跳过备份必须写明原因（`skip_backup: true` + `reason`），并单独审计。

### 5.2 显式回滚

```bash
curl -X POST .../operations -d '{"operation_type":"rollback",
  "params":{"target_image":"flash-agent-runtime:0.1.0"}}'
```

### 5.3 手工兜底（管理面不可用时）

```bash
docker stop flash-agent-runtime-1
docker run -d --name flash-agent-runtime-1 --network flash-agent_default \
  -v flash-agent_runtime-data:/data -v flash-agent_runtime-workspace:/workspace \
  <旧镜像>            # 卷名保持不变，数据不丢
```

---

## 6. 备份与恢复（AT-017）

### 6.1 在线备份

```bash
curl -X POST http://console/api/v1/backups -H "X-CSRF-Token: $CSRF" -H "Origin: $ORIGIN"
curl http://console/api/v1/backups/$BACKUP_ID/verify
```

- 使用 SQLite Online Backup API，WAL 活跃时也可得到一致快照；
- 备份后立即 `integrity_check` + `foreign_key_check` + 表数量校验；
- 备份文件带 SHA-256；数据库与备份同卷时务必再做外部异地备份。

### 6.2 恢复（就地）

1. **停止 Console**（避免连接池持有即将被替换的文件）。
2. 用备份恢复目标库（保留 `.pre-restore` 安全副本）：

```bash
docker exec -it flash-agent-console-1 python - <<'PY'
from console.db.backup import restore_backup
print(restore_backup("/data/backups/<file>.db", "/data/flash_agent_console.db"))
PY
```

3. 启动 Console；`/ready` 应返回 `ok`（WAL 会重新开启）。
4. 抽查：用户/角色、最近配置版本、审计事件数量。

> 恢复会替换数据库文件，**必须重启进程**：旧连接持有失效文件句柄，会报
> `disk I/O error`（演练脚本已验证该现象与重启后的正确行为）。

### 6.3 空机器恢复（灾难恢复）

```bash
# 新机器上先起 console（空卷）→ 停止 → 用备份文件覆盖目标库 → 再启动
cp /外部备份/<file>.db /data/flash_agent_console.db
docker start flash-agent-console-1
curl -s http://127.0.0.1:18000/ready
```

备份文件本身即完整库（含 Schema 与 `alembic_version`），无需先跑迁移；
`/ready` 的表数量校验会确认 Schema 完整。

### 6.4 备份/恢复演练脚本（可重复执行，留存证据）

```bash
.venv/bin/python scripts/backup_restore_drill.py \
  --workdir /tmp/fa-drill \
  --report tests/e2e/artifacts/backup_restore_drill.json
```

演练内容（17 项断言）：全新库迁移+引导 → 在线备份+校验 → 制造变更 →
就地恢复（变更消失、`.pre-restore` 存在、WAL 恢复、管理员可查）→
空机器恢复（表齐全、可读）→ 全表行数与备份一致。失败退出码 1。

最近一次演练结果：**17/17 PASS**（`tests/e2e/artifacts/backup_restore_drill.json`）。

---

## 7. 磁盘满 fail-closed（C-05）

原则：**宁可拒绝写入，也不写坏库 / 不谎报成功**。

| 场景 | 行为 |
|---|---|
| 写请求（POST/PUT/PATCH/DELETE）前预检空间不足 | `507 STORAGE_FULL`，`details.retryable=false`，不落任何数据 |
| 运行期 SQLite 返回 `disk is full` | 映射为 `507 STORAGE_FULL`，明确「本次写入未生效」 |
| `database is locked` | `503 DB_BUSY` + `Retry-After: 1`（可重试，事务已回滚） |
| 在线备份空间不足 | 备份不创建，`507 STORAGE_FULL`（不留半截文件） |
| 磁盘满时的读请求 / `/health` | 正常工作（便于导出与排障） |
| 磁盘满时的 `/ready` | `503`，`status=storage_full`（编排器摘流量） |

处置步骤：清理旧备份/日志 → 确认 `df -h` → 重新发起被拒绝的写操作
（预检通过后自动恢复，无需重启）。阈值 `FA_MIN_FREE_DISK_BYTES`，默认 50 MiB；
仅在排障时可临时 `FA_STORAGE_GUARD_ENABLED=false` 关闭预检（不推荐）。

---

## 8. 排障速查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `database is locked` | 长事务/外部进程写库 | 检查是否有第二个写入者；确认 WAL 与 `busy_timeout`；勿把库放网络盘 |
| `/ready` = `migrating` | 迁移未完成 | 手动执行 `scripts/migrate_and_bootstrap.py` |
| `/ready` = `storage_full` | 磁盘空间低于阈值 | 清理空间；见 §7 |
| Runtime 一直 `offline` | WSS 未连通 / Token 失效 | 看 Runtime 日志；重新签发 Enrollment Token |
| Node 拒绝容器动作 | 未配置 `FA_NODE_DOCKER_API`，或 mTLS 材料缺失/损坏 | 配置 Docker API over TCP（禁止 docker.sock）；看 `GET /ready` 的 `docker_tls.state`（`missing`=三件套没配、`error`=证书读不到/不配对/加密私钥） |
| 升级后 Operation `reconcile_required` | 回滚后仍不健康 | 人工检查镜像/卷；按 §5.3 兜底 |
| 登录 401/403 | Cookie/CSRF/Origin 不匹配 | 检查 `FA_ALLOWED_ORIGINS` 与 `FA_COOKIE_SECURE` |
| `/health` 响应偶发秒级 | 长写事务（备份/导入）与只读请求争锁 | 已修复：写闸移出事件循环 + 活跃时间写非阻塞跳过；若仍出现，看 `FA_GATE_SLOW_WARN` 日志里的长事务 hint |
| Secret 接口 503 | 未注入 `FA_MASTER_KEY` | 按 `.env.example` 注入主密钥（compose 已用 `${VAR:?}` 强制） |

### 8.1 Console 重启后的设备状态抖动（N-06，属预期）

- Console 的设备在线表（`ControlHub`）与 Operation 派发队列**保存在进程内存**。
  Console 重启后：

  1. 所有 Runtime/Node 会先显示 `offline`，直到各自的心跳/重连把状态刷回 `online`
     （默认 15s 心跳、45s 离线阈值 ⇒ 最坏 ~45s 的抖动，属预期，不要据此判断设备故障）；
  2. 重启前已下发但未收到 `OPERATION_ACK` 的 Operation 会停在
     `unknown` / `reconcile_required`，**不会自动重放**（避免重复执行非幂等操作）；
     需人工确认后调用 `POST /api/v1/operations/{id}/reconcile` 对账；
  3. Runtime 侧不受影响：本地 `applied` / `last_good` 配置与 Session 都在持久卷上，
     断连期间继续用 `last_good` 提供服务（AT-011）。
- 排障建议：Console 重启后先等一轮心跳（≤45s）再判断设备状态；不要用「重启后立刻全绿」当作健康标准。
- 未交付：重连后自动对账（现为人工 reconcile），列入下一迭代。

---

## 9. 部署验收清单

按顺序执行，全部通过方可交付：

1. `curl /health` = 200，`curl /ready` = `status=ok`，`table_count=28`（迁移链到 0006）。
2. `docker exec flash-agent-console-1 python /app/smoke.py` 退出码 0（§3.3）。
3. `.venv/bin/python -m pytest` 全绿（含单测/契约/验收）。
4. `scripts/backup_restore_drill.py` 17/17 PASS。
5. 升级演练：指定固定 tag 镜像 → 阶段事件齐全；构造失败 → `rolled_back` 且卷仍在。
6. 磁盘满演练：`FA_MIN_FREE_DISK_BYTES` 设超高 → 写请求 507、读请求正常、`/ready` 503。
7. **脚本直跑**（不带 `PYTHONPATH`）：`docker run --rm --entrypoint sh <console镜像> -c
   'cd /app && python scripts/migrate_and_bootstrap.py --database-url sqlite:////tmp/t.db
   --admin-username admin --admin-password "…"'` 退出码 0（DEF-012 回归；容器内
   `PYTHONPATH` 必须为空，否则测不出该缺陷）。
8. **全栈版本一致**：`docker ps` 里 console / mock-llm / mock-mcp 的镜像 tag 与 digest 同源
   （mock-mcp 不随 console 依赖链重建，须单独 `up -d`，见 08 章 §2.5.5）。
9. **构建版本可对账**（DEF-012 快审 INFO-02）：构建/部署时注入 `FA_BUILD_REVISION=<commit>`，
   `curl /ready | jq .build_revision` 回显该 commit。历史上出现过"运行中的容器是哪个 commit
   构建的"只能靠推断（77 vs 79 paths 那次），注入后契约/行为差异可直接定位。
10. **回归证据口径**（DEF-012 快审 INFO-03）：`pyproject.toml` 已配 `addopts = "-q"`，
    再叠加 `-q` 会让 pytest 不打印 `N passed` 摘要行。取证请用
    `.venv/bin/python -m pytest -o addopts="" --junitxml=junit.xml`（或直接 `pytest`），
    让「passed 摘要 + junit 用例数」两条天然可核对。
