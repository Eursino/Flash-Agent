# FlashAgent 测试服务器部署文档包

面向「把系统真正部署到测试服务器」的完整、可复现文档。
所有命令、环境变量、端口都来自实际代码；v1.0（SQLite）基线的关键路径已在 compose 环境实测跑通，
真实输出摘要见 §3。v1.1 已切到 PostgreSQL 16（SQLite 退役），数据库相关判据以本文 §2 与
`11_sqlite_to_pg_migration.md` 为准。

---

## 1. 文档索引

| 文件 | 内容 | 什么时候看 |
|---|---|---|
| [00_overview.md](00_overview.md) | 架构、验收拓扑（1 Console + 2 Node + 3 Runtime）、端口清单、网络/防火墙、资源建议 | **先看这个** |
| [01_prerequisites.md](01_prerequisites.md) | OS/Docker/Compose 版本、**Docker Hub 不可达时的镜像获取方案**、目录规划 | 装机器 |
| [02_console.md](02_console.md) | Console 构建、**完整环境变量清单**、主密钥注入、数据卷与备份、Alembic、管理员、TLS、健康检查 | 部署 Console |
| [03_frontend.md](03_frontend.md) | 前端构建（生产无 MSW 三层门控验证）、4 个 VITE_* 变量、nginx/缓存策略、API/WSS 反代、同源/跨源 Cookie/CSRF 边界、浏览器兼容与最小分辨率、前端故障排查手册（frontend_dev 审校 + 端到端实测） | 部署前端 |
| [04_node_supervisor.md](04_node_supervisor.md) | Node 部署、enrollment、**Docker API TLS**、Label 白名单、安全约束 | 部署 2 个 Node |
| [05_runtime.md](05_runtime.md) | Runtime 部署、一次性令牌注册全流程、`/data` `/workspace`、非 root、配置与 last_good | 部署 3 个 Runtime |
| [06_registration_walkthrough.md](06_registration_walkthrough.md) | **端到端演练**（命令 + 实测输出）：登录 → 2 Node → 3 Runtime → 配置 → L1~L4 → 重启 | 第一次跑通 |
| [07_config_secrets.md](07_config_secrets.md) | 模型 Provider / MCP / 企微 Channel 配置、SecretRef 密钥注入、`.env.example` 全模板 | 配模型与密钥 |
| [08_operations.md](08_operations.md) | 备份/恢复（`pg_dump` 到全新空库，含演练）、升级/回滚、日志、监控、磁盘满 fail-closed | 日常运维 |
| [09_troubleshooting.md](09_troubleshooting.md) | 常见故障「现象→原因→解决」，全部来自实测 | 出问题时 |
| [10_security_checklist.md](10_security_checklist.md) | 部署安全核对清单（带验证命令） | 上线前逐项打勾 |
| [11_sqlite_to_pg_migration.md](11_sqlite_to_pg_migration.md) | v1.0 存量 **SQLite → PostgreSQL 16** 导入（preflight / 副本升级 / 复制 / 校验 / 回滚 / 演练） | 老库搬迁 |

---

## 2. 快速开始（最短路径：1 Console + 1 Node + 1 Runtime）

目标：30 分钟内跑通「登录 → 设备上线 → 配置下发 → L1~L4 通过」。
完整 2 Node + 3 Runtime 的流程见 `06_registration_walkthrough.md`。

### 2.1 前置

```bash
docker version --format '{{.Server.Version}} / API {{.Server.APIVersion}}'   # ≥ 24
docker-compose version || docker compose version                              # v2.x
```

数据库前置（v1.1 起 PostgreSQL 16 是唯一引擎，SQLite 已退役）：

| 项 | 要求 | 核对命令 |
|---|---|---|
| PG 服务端 | ≥ 15（`FA_PG_MIN_SERVER_VERSION` 默认 15，基线 16） | `psql -c 'SHOW server_version'` 或 `docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -tAc 'SHOW server_version'` |
| vector 扩展 | 必需（Console 启动预检 fail-closed） | `psql -c "SELECT extversion FROM pg_extension WHERE extname='vector'"`，缺失先 `CREATE EXTENSION IF NOT EXISTS vector;` |
| 客户端 `pg_dump`/`pg_restore` | 大版本 ≥ 服务端 | `pg_dump --version`（console 镜像内置 PGDG `postgresql-client-16`） |
| 数据盘 | 本地盘（禁止 NFS/SMB） | `df -T <PGDATA 所在挂载点>` |

- compose 拓扑自带 `postgres` 服务（默认 `dockerproxy.net/pgvector/pgvector:pg16`，可用 `FA_PG_IMAGE` 覆盖），无需另装；
- 用外部 PG 时：先建库、装 vector 扩展，DSN 带 `sslmode=require`，并把
  `FA_ALLOW_INSECURE_PG` 置 0（非 localhost 明文连接会被启动预检拒绝）。

没有 compose 插件时用独立二进制（本机实测 v2.40.3）：

```bash
sudo install -m 0755 docker-compose /usr/local/bin/docker-compose
```

### 2.2 准备环境变量

```bash
cd backend/flash-agent-backend
cat > /opt/flash-agent/compose.env <<EOF
FA_ENV=development
FA_LOG_LEVEL=INFO
FA_SESSION_SECRET=$(openssl rand -hex 32)
FA_MASTER_KEY=$(openssl rand -base64 48)
FA_MASTER_KEY_VERSION=1
# PostgreSQL：compose 用 FA_PG_* 拼出 console 的 FA_DATABASE_URL（口令必填）
FA_PG_USER=flashagent
FA_PG_DB=flashagent
FA_PG_PASSWORD=$(openssl rand -hex 24)
# 开发拓扑走 compose 内网明文，置 1（启动打印 WARNING）；生产 / 外部 PG 必须置 0 且 DSN 带 sslmode=require
FA_ALLOW_INSECURE_PG=1
FA_BOOTSTRAP_ADMIN_USERNAME=admin
FA_BOOTSTRAP_ADMIN_PASSWORD=AdminPassw0rd!2026
FA_RUNTIME_INTERNAL_TOKEN=$(openssl rand -hex 32)
FA_NODE_ACTION_TOKEN=$(openssl rand -hex 32)
FA_CONSOLE_PORT=18000
FA_MOCK_LLM_PORT=18090
FA_MOCK_MCP_PORT=18091
EOF
chmod 600 /opt/flash-agent/compose.env
```

### 2.3 构建镜像（Docker Hub 不可达时见 01 章 §5）

```bash
docker build -f deploy/Dockerfile.console -t flash-agent-console:0.1.0 .
docker build -f deploy/Dockerfile.runtime -t flash-agent-runtime:0.1.0 .
docker build -f deploy/Dockerfile.node    -t flash-agent-node:0.1.0    .
```

> console 镜像构建会从 PGDG 装 `postgresql-client-16`（`--build-arg PG_MAJOR` 可换大版本），
> 默认 key/仓库走国内腾讯云镜像（`PGDG_MIRROR` / `PGDG_KEY_URL` 可覆盖），
> 供在线备份进程内调用 `pg_dump`/`pg_restore`；完全离线时按 01 章 §5.3 的「以已有镜像为基座」方式把客户端装进基座。

### 2.4 起 Console + Mock（含 postgres）

```bash
docker-compose --env-file /opt/flash-agent/compose.env \
  -f deploy/docker-compose.yml up -d
curl -s http://127.0.0.1:18000/ready | python3 -m json.tool
```

期望 `status=ok`、`database.storage_profile=postgresql`、
`database.alembic_head=0014_backup_metadata`、`table_count ≥ 29`（下限判断），
且 `database.synchronous_commit=on`、`database.in_recovery=false`。

> `postgres` 服务只 `expose` 5432（不发布到宿主机），console 通过 `depends_on:
> service_healthy` 等 `pg_isready` 通过后再启动；首次建库会执行
> `deploy/postgres/initdb/01_extensions.sql` 建 `vector` 扩展。

### 2.5 登录并预登记 1 Node + 1 Runtime

```bash
LOGIN=$(curl -s -c /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -d '{"username":"admin","password":"AdminPassw0rd!2026"}')
CSRF=$(printf '%s' "$LOGIN" | sed -n 's/.*"csrf_token":"\([^"]*\)".*/\1/p')

NODE=$(curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/nodes \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"node-a"}' | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')

RT=$(curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/runtimes \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d "{\"name\":\"rt-1\",\"node_id\":\"$NODE\"}" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')

NODE_TOKEN=$(curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/nodes/$NODE/enrollment \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  | sed -n 's/.*"enrollment_token":"\([^"]*\)".*/\1/p')

RT_TOKEN=$(curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/runtimes/$RT/enrollment \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  | sed -n 's/.*"enrollment_token":"\([^"]*\)".*/\1/p')
```

### 2.6 起 Runtime 与 Node

```bash
# Runtime
docker volume create fa-rt-1-data
docker run --rm -u root -v fa-rt-1-data:/data --entrypoint sh flash-agent-runtime:0.1.0 \
  -c "chown -R 10001:10001 /data"
docker run -d --name fa-runtime-1 --network flash-agent_default \
  --label com.flashagent.managed=true \
  --label com.flashagent.node_id=$NODE \
  --label com.flashagent.runtime_id=$RT \
  -e FA_RUNTIME_ID=$RT -e FA_RUNTIME_NAME=rt-1 \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_ENROLLMENT_TOKEN=$RT_TOKEN \
  -e FA_RUNTIME_STATE_DIR=/data \
  -e FA_RUNTIME_INTERNAL_TOKEN=$FA_RUNTIME_INTERNAL_TOKEN \
  -e FA_PROVIDER_BASE_URL=http://mock-llm:8090/v1 -e FA_PROVIDER_MODEL=mock-small \
  -e FA_MOCK_MCP_URL=http://mock-mcp:8091 \
  -v fa-rt-1-data:/data flash-agent-runtime:0.1.0

# Node
docker volume create fa-node-a-data
docker run --rm -u root -v fa-node-a-data:/data --entrypoint sh flash-agent-node:0.1.0 \
  -c "chown -R 10001:10001 /data"
docker run -d --name fa-node-a --network flash-agent_default \
  -e FA_NODE_ID=$NODE -e FA_NODE_NAME=node-a \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_NODE_ENROLLMENT_TOKEN=$NODE_TOKEN \
  -e FA_NODE_STATE_DIR=/data \
  -e FA_NODE_ACTION_TOKEN=$FA_NODE_ACTION_TOKEN \
  -e FA_NODE_RUNTIME_CONTAINER=fa-runtime-1 \
  -e FA_NODE_RUNTIME_HEALTH_URL=http://fa-runtime-1:8080/health \
  -v fa-node-a-data:/data \
  flash-agent-node:0.1.0 uvicorn node.service:app --host 0.0.0.0 --port 8092
```

### 2.7 验证

```bash
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/nodes     | python3 -m json.tool
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes  | python3 -m json.tool
```

期望：Node `online`、Runtime `online` 且 `applied == desired`。
接着跑 L1~L4：

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/runtimes/$RT/tests \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -H "X-CSRF-Token: $CSRF" -H "Idempotency-Key: quick-$RANDOM" \
  -d '{"level":"agent_e2e","prompt":"请回复 pong"}'
```

详细解释见 `06_registration_walkthrough.md`。

---

## 3. 历史实测结论（v1.0 SQLite 基线，可复现证据摘要）

> **口径说明**：下表是 **v1.0（SQLite/WAL）** 的实测记录，保留作为回归对照；v1.1 已把
> SQLite 退役，PostgreSQL 16 是唯一引擎。凡涉及库的判据在 v1.1 下按下面的「PG 口径差异」读，
> 老库搬迁见 `11_sqlite_to_pg_migration.md`。

| 项 | v1.0 结果（SQLite，历史） |
|---|---|
| Console 镜像（HEAD 代码重建） | `/ready` → `status=ok`，`user_version=5`，`table_count=28` |
| 迁移链 | `0001 → 0002 → 0003 → 0004 → 0005 → 0006` 全部执行，`roles_created=6`、`admin_created=True` |
| 登录 / `/me` | 200，`roles=["system_admin"]` |
| 设备注册 | 2 Node + 3 Runtime 全部 `online` |
| 默认配置 | 3 个 Runtime 自动 `applied`（`fa061d21-...`） |
| 配置发布 + 下发 | 发布 v2 → `config:apply` 202 → `applied=v2`、`reconcile_status=in_sync` |
| `last_good` 推进 | 健康观察窗口后 3 个 Runtime 的 `last_good` 均推进到 v2 |
| L1~L4 | 4/4 `succeeded`（L2/L4 `ttft_ms≈15`、L4 `model_calls=1`） |
| Runtime 重建（不带令牌） | 凭证/配置保留，`config_loaded=true`，Console 侧恢复 `online` |
| Console 重建 | 约 59 秒后 2 Node + 3 Runtime 全部回到 `online` |
| 在线备份 | 201，`size_bytes=634880`，`verify` → `integrity=ok`、`foreign_key_violations=0`、28 张表 |
| 备份/恢复演练 | 17/17 PASS（v1.0 的 SQLite 路径；v1.1 用 `scripts/backup_restore_drill.py --dialect postgres --pg-url "$FA_TEST_PG_URL"`，需 `pg_dump`/`pg_restore` 与 `createdb` 权限） |
| 密钥 | 创建 → 列表脱敏（`value=null`）→ `reveal` 明文长度/SHA-256 与原文一致，产生审计 |
| MCP stdio | 400 拒绝（"V1 不交付"） |
| 前端生产构建 | `npm run build` 成功（11.77s），`dist/` 无 `mockServiceWorker` |
| 升级 Operation（Node 未配 Docker API） | `failed / phase=rejected`，消息"Node 拒绝执行：容器后端不支持归属 Label 校验"，备份已前置完成 |

PG 口径差异（v1.1，判据以代码为准）：

| 项 | v1.0（SQLite，历史） | v1.1（PostgreSQL 16） |
|---|---|---|
| 就绪判据 | `user_version=5` + `table_count=28` | `database.storage_profile=postgresql` + `alembic_head=0014_backup_metadata` + `table_count ≥ 29`（下限）+ `synchronous_commit=on` + `in_recovery=false` |
| 热库位置 | `/data/flash_agent_console.db`（console-data 卷） | 命名卷 `postgres-data`（本地盘）；console-data 只放备份 |
| 备份产物 | Online Backup API → `.db` | `pg_dump --format=custom` → `.dump` |
| 备份校验 | `integrity_check` + `foreign_key_check` | `pg_restore --list`（字段 `integrity`/`dialect`/`backup_format`） |
| 恢复 | `.pre-restore` 副本 + 重新校验 | `pg_restore` 到**全新空库** |
| 连接约束 | 本地文件路径 + 写闸 | 非 localhost 强制 `sslmode=require`（`FA_ALLOW_INSECURE_PG=1` 仅测试） |

---

## 4. 文档与代码版本对应

| 仓库 | commit | 说明 |
|---|---|---|
| `backend/flash-agent-backend` | `da2d81e`（`da2d81eb87996787110f14f2a035575ea0d7be8f`） | 本套文档描述的代码基线（N-11/12/13 收尾后） |
| `frontend/flash-agent-frontend` | `2c88330`（`2c88330e0040bf7f81a0a29c4200ddde4293d6c0`） | 前端基线（R3 清理轮） |

文档包位置：

- 项目级（供人阅读）：`docs/deployment/`
- 后端仓库内副本：`backend/flash-agent-backend/docs/deployment/`

> 文档与代码同步规则：任何改了端口/环境变量/端点的提交，必须同 PR 更新对应章节；
> 版本对应表的 commit 只在**发版**时更新，日常提交不必改。

---

## 5. 本套文档的边界（别当成已实现）

| 能力 | 状态 |
|---|---|
| MCP `stdio` / `sse` 传输 | ❌ V1 不交付（接口层直接拒绝） |
| 浏览器实时事件 `/api/v1/ws/events` | ❌ 不交付（前端自动轮询兜底） |
| 配置体 `provider.api_key_ref` 自动解析 | ✅ 已接线（DEF-PV001-01 统一口径）：Runtime 凭设备身份向 Console 取值，生产与测试中心同口径；`FA_PROVIDER_API_KEY` 仅作兼容兜底；vision 密钥独立隔离不回落主密钥（M2/M2b） |
| Console 重启后在途 Operation 自动对账 | ❌ 需人工 `POST /operations/{id}/reconcile` |
| 单 Node 管理多 Runtime 的镜像升级/回滚 | ❌ 不交付（`FA_NODE_RUNTIME_CONTAINER` 为单值） |
| Node 的 Docker API 客户端证书（mTLS） | ❌ 未实现；测试环境用 `tlsverify:false` + 防火墙限制 |
| 真实企微生产接入 | 测试环境只做配置登记，运行期按 Mock 验证 |

已知遗留（详见 `08_operations.md` §7）：

1. `config:apply` 的 Operation 记录可能出现 `failed` 而配置实际已生效 —— 以 `/runtimes/{id}/state` 为准；
2. `scripts/backup_restore_drill.py` 的 PG 演练入口是 `--dialect postgres --pg-url "$FA_TEST_PG_URL"`
   （需要 `pg_dump`/`pg_restore` 与 `createdb` 权限）；v1.0 那句「容器内需 `env -u FA_DATABASE_URL`」
   已不适用（SQLite 运行时退役）；
3. `console/api/routes/health.py` 的 `EXPECTED_TABLES=29` 是**下限**判断（`len < 29` 才 503），
   低于迁移链实际产出的表数属正常；v1.0 文档里「`table_count=28` 等值」的判据不再适用。

---

## 6. 维护约定

- 文档改动请与代码同一提交（或紧邻提交），不要"先写文档后补代码"；
- 命令块统一使用 `docker-compose`（无插件环境）形式，插件用户自行换成 `docker compose`；
- 所有"实测"标注必须来自真实执行，禁止粘贴推测输出；
- 新增环境变量时，同步更新 `02_console.md` §2 / `04` §2 / `05` §2 与 `07` §7 的模板。
