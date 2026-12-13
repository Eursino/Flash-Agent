# 00 · 架构与测试拓扑总览

本文件回答三个问题：**要部署什么（组件）**、**它们怎么连（网络/端口）**、**测试服务器要多大（资源）**。

- 需求基线：`FA-PRD-SRS-001 v1.0`（§7 设备接入 / §8 部署运维 / §9 安全 / §12 镜像规范）
- 代码基线：`backend/flash-agent-backend` @ `da2d81e`（详见 `README.md` 的版本对应表）
- 本文所有端口、环境变量、路径均可在代码中查证，出处见每节末尾「代码依据」。

---

## 1. 测试验收拓扑

验收标准（本部署文档按此规模编写；历史实测记录见 `README.md` §3，v1.1 的 PG 拓扑见 `11_sqlite_to_pg_migration.md`）：

| 角色 | 数量 | 说明 |
|---|---|---|
| Console | 1 | 管理面 API + PostgreSQL 16（pgvector）+ WSS 控制面 |
| PostgreSQL | 1 | 唯一数据库（compose 服务 `postgres`，数据在 `postgres-data` 本地卷，仅内网可达） |
| Node Supervisor | 2 | 每个 Node 管自己那台宿主机上的 Runtime 容器 |
| Runtime | 3 | 承载 flash 执行内核，按 Node 分布（实测 2 + 1） |

```
                         ┌──────────────────────────────┐
   浏览器 ──HTTPS──▶     │  nginx（静态资源 + /api 反代） │
                         └───────────────┬──────────────┘
                                         │ http://console:8000
                         ┌───────────────▼──────────────┐
                         │      Console (FastAPI)       │
                         │  · /api/v1 CRUD + 审计         │
                         │  · WSS /api/v1/control/connect │
                         │  · PG 16 + pgvector (:5432)     │
                         └───┬───────────────┬──────────┘
              WSS 控制通道    │               │  WSS 控制通道
        (设备主动连出，反向)   │               │
                  ┌──────────▼─────┐   ┌─────▼──────────┐
                  │ Node Supervisor│   │ Node Supervisor│
                  │   :8092        │   │   :8092        │
                  │ Docker API TLS │   │ Docker API TLS │
                  └──┬──────────┬──┘   └─────┬──────────┘
              restart│          │restart      │restart
                  ┌──▼───┐  ┌───▼──┐      ┌───▼──┐
                  │RT-1  │  │RT-3  │      │RT-2  │
                  │:8080 │  │:8080 │      │:8080 │
                  └──┬───┘  └───┬──┘      └───┬──┘
                     └──────────┴─────────────┘
                                 │ OpenAI 兼容 HTTP
                        ┌────────▼────────┐
                        │ 模型供应商 / Mock │
                        └─────────────────┘
```

要点：

1. **所有设备侧连接都是设备主动连出 Console**（WSS），Console 不主动拨号设备 —— 因此设备可以部署在 NAT 后，只需能访问 Console。
2. **Console 与设备之间只用 WSS 控制通道**；Node 对容器的操作走 **Docker API over TLS**，不使用 `docker.sock`。
3. **Runtime 不挂载 `docker.sock`、不 privileged**，它只负责跑 Agent，不负责管理容器。
4. 前端是纯静态资源，由 nginx 托管并反代 `/api`。
5. **Console 的数据面是 PostgreSQL 16 + pgvector**（v1.1 起唯一引擎，SQLite 已退役）：只经
   compose 内网 5432 访问，数据在 `postgres-data` 本地卷；备份产物落在 `console-data` 卷
   （可异地同步），库与备份分卷是有意为之。

---

## 2. 组件与镜像

| 组件 | 镜像（compose 服务名） | 容器端口 | 职责 | 代码入口 |
|---|---|---|---|---|
| Console | `flash-agent-console` | 8000 | 管理面 API、PostgreSQL 访问（psycopg）、WSS 控制面、审计、备份 | `console/main.py` |
| PostgreSQL | `dockerproxy.net/pgvector/pgvector:pg16`（compose 服务 `postgres`，`FA_PG_IMAGE` 可覆盖） | 5432 | 唯一数据库（数据在 `postgres-data` 卷；备份产物在 console-data） | `deploy/postgres/initdb/01_extensions.sql` |
| Mock LLM | 复用 Console 镜像 | 8090 | OpenAI 兼容假模型（text/tool/rogue/error/timeout 场景） | `mocks/mock_llm.py` |
| Mock MCP | 复用 Console 镜像 | 8091 | MCP 假服务（只读 + 写工具、审批校验） | `mocks/mock_mcp.py` |
| Runtime | `flash-agent-runtime` | 8080 | flash 执行内核、本地 Session、控制客户端 | `runtime/service.py` |
| Node | `flash-agent-node` | 8092 | Supervisor（restart/start/stop/recreate/upgrade/rollback） | `node/service.py` |
| 前端 | 无镜像（静态） | — | Vue 3 控制台 | `frontend/flash-agent-frontend` |

三个业务镜像共用同一安全基线：**非 root（uid/gid 10001）、`cap_drop: ALL`、`no-new-privileges: true`**。
`postgres` 服务同样 `no-new-privileges` + `cap_drop: ALL`（entrypoint 需要 root 起步再降权，
因此只加回 CHOWN/DAC_OVERRIDE/FOWNER/SETGID/SETUID 五个能力），且 5432 只 `expose` 不发布。

---

## 3. 端口清单

「对外」= 需要在测试服务器之外可达（比如从你的工作站访问）。

| 端口 | 归属 | 协议 | compose 中是否发布到宿主 | 是否对外 | 用途 |
|---|---|---|---|---|---|
| 80 / 443 | nginx（需自行部署） | HTTP/HTTPS | 是（你自己配） | **是** | 前端静态资源 + `/api` 反代 |
| 18000 | Console | HTTP + WebSocket | 是（`${FA_CONSOLE_PORT:-18000}` → 8000） | 视部署 | 管理面 API；设备 WSS 也走这个端口 |
| 8000 | Console（容器内） | HTTP/WS | 否 | — | 容器内监听端口 |
| 18090 | Mock LLM | HTTP | 是 | 否（仅联调） | 假模型 OpenAI 兼容端点 |
| 18091 | Mock MCP | HTTP | 是 | 否（仅联调） | 假 MCP 端点 |
| 8080 | Runtime | HTTP | **否**（`expose`） | **否** | `/health`、`/ready`、`/v1/execute`（管理口，需 `FA_RUNTIME_INTERNAL_TOKEN`） |
| 8092 | Node | HTTP | **否**（`expose`） | **否** | `/health`、`/ready`、`/actions/{action}`（需 `FA_NODE_ACTION_TOKEN`） |
| 5432 | PostgreSQL（compose 服务 `postgres`） | PostgreSQL 协议 | **否**（`expose`） | **否** | Console 的数据库连接；DSN 由 `FA_PG_*` 拼出，非 localhost 必须 TLS |
| 2376 | Docker Engine（宿主机） | HTTPS | 否（由 dockerd 提供） | **否** | Node 操作容器的 Docker API，**必须 TLS** |
| 5173 | Vite dev server | HTTP | 否 | 否 | 仅本地前端开发 |
| 4173 | `vite preview` | HTTP | 否 | 否 | 仅前端产物本地预览 |

> **实测注意（重要）**：compose 的端口发布绑定在 **Docker 宿主机** 上。如果你在一个容器里的 shell 执行
> `curl 127.0.0.1:18000`，会得到 `Connection refused` —— 因为发布端口属于宿主机命名空间。
> 验证时请从宿主机执行，或用 `docker exec <console> python -c ...` 在容器内自测。
> 本次文档验证就是在容器内网完成的（见 06 章）。

控制通道的 WebSocket 路径（设备侧，浏览器不用）：

| 路径 | 使用方 | 鉴权 |
|---|---|---|
| `WS /api/v1/control/connect/runtime` | Runtime | 请求头 `X-Device-Credential`（或 `Authorization: Bearer`） |
| `WS /api/v1/control/connect/node` | Node | 同上 |

---

## 4. 网络与防火墙

设计原则：**只有 Console 的管理端口需要对外开放，设备端口一律不暴露。**

| 源 | 目标 | 端口 | 必须？ | 说明 |
|---|---|---|---|---|
| 你的工作站 | 测试服务器 | 443（或 80） | 是 | 浏览器访问前端 |
| 你的工作站 / 自动化 | 测试服务器 | 18000（或经 nginx 的 `/api`） | 是 | 调 API；生产建议只经 nginx |
| Node 宿主机 | Console | Console 端口 | 是 | WSS 控制通道（长连接，心跳 15s） |
| Runtime 宿主机 | Console | Console 端口 | 是 | WSS 控制通道 + 配置拉取 |
| Node | 本机 dockerd | 2376 (TLS) | 是 | 容器操作 |
| Console | PostgreSQL（compose 内网服务 `postgres`） | 5432 | 是 | 数据库连接；用外部 PG 时同样只放行 Console 主机 |
| Runtime | 模型供应商 | 443 / 内网端口 | 是 | OpenAI 兼容 API |
| Console | 任意 | — | 否 | Console 不主动连设备（除 Node 通过控制通道下发命令） |
| 外部 | 8080 / 8092 / 5432 | — | **禁止** | Runtime/Node 管理口与 PG 端口都不得暴露 |

防火墙最小化规则（示例，`iptables`/安全组等价语义）：

```bash
# 允许：管理面（生产建议只放行 443，由 nginx 反代 /api 与 WSS）
# 拒绝：设备管理口直接对外
# 允许：仅 Console 主机可访问 dockerd 2376（供 Node 使用）
```

---

## 5. 存储与数据布局

| 位置 | 内容 | 谁写 | 持久化要求 |
|---|---|---|---|
| 命名卷 `postgres-data`（`/var/lib/postgresql/data`） | PG 集群数据：表、WAL、`vector` 扩展 | `postgres` 服务 | **必须持久卷 + 本地盘**；NFS/SMB/FUSE 一律禁止（PG 依赖本地 fsync 与文件锁语义） |
| 命名卷 `console-data` → `/data/backups/` | 在线备份产物 `flash_agent_console-<UTC时间戳>-<短码>.dump`（`pg_dump --format=custom`，可 `pg_restore --list` 校验） | Console | 持久卷；**另做异地副本**（同卷不算备份） |
| `/data`（Runtime） | `config.json`、`credential.json`、`sessions/`、`test_sessions/` | Runtime | **必须持久卷**（凭证 0600） |
| `/workspace`（Runtime） | Agent 工作区/产物 | Runtime | 持久卷 |
| `/data`（Node） | `credential.json` | Node | 持久卷（凭证 0600） |

> **库与备份分卷**：`postgres-data` 只放数据库文件（本地盘），`console-data` 只放备份产物与
> 运行期临时文件 —— 这样备份可以直接异地同步，而不用碰 PG 的数据卷。
> 存量 v1.0 的 `/data/flash_agent_console.db`（SQLite WAL）已随运行时退役，只作为
> `scripts/migrate_sqlite_to_pg.py` 的**只读导入源**存在（见 `11_sqlite_to_pg_migration.md`）。

> Runtime 的状态目录由 **`FA_RUNTIME_STATE_DIR`** 决定（默认 `./var/runtime`）；
> 镜像里只设了 `FA_RUNTIME_CONFIG_DIR=/data`，**代码并不读 `FA_RUNTIME_CONFIG_DIR`**。
> 因此容器部署必须显式设置 `FA_RUNTIME_STATE_DIR=/data`，否则凭证与 last_good 会落在容器可写层，
> 容器重建即丢失。Node 同理：`FA_NODE_STATE_DIR=/data`。

---

## 6. 资源建议（测试服务器）

| 组件 | CPU | 内存 | 磁盘 | 说明 |
|---|---|---|---|---|
| Console | 1 vCPU | 512 MB | 1 GB（含备份） | FastAPI + psycopg，单进程 |
| PostgreSQL 16 + pgvector | 1 vCPU | 512 MB–1 GB | 5 GB（数据 + WAL，按库增长） | 与 Console 同机时可复用；数据卷必须本地盘 |
| Mock LLM / Mock MCP | 0.5 vCPU | 256 MB | — | 仅联调用，可与 Console 同机 |
| 每个 Runtime | 1 vCPU | 512 MB–1 GB | 2 GB（`/data` + `/workspace`） | 取决于模型与工具 |
| 每个 Node Supervisor | 0.2 vCPU | 128 MB | 100 MB（状态） | 仅转发容器动作 |
| nginx | 0.2 vCPU | 64 MB | — | 静态资源 |
| **合计（1 PG + 1 Console + 2 Node + 3 Runtime + Mock）** | **≈ 5 vCPU** | **≈ 5 GB** | **≥ 25 GB** | 建议磁盘 ≥ 40 GB，留出备份与镜像空间 |

空间不足时（PG 模式）：

- `FA_MIN_FREE_DISK_BYTES`（默认 50 MiB）：`/ready` 的 `storage.low_space` 告警线与就绪阈值；
- `FA_MIN_FREE_DISK_MB`（默认 50 MiB，与 v1.0 同名）：PG 下**仅作告警线**；
- **PG 不做写前空间阻断**：真正写不下时由数据库返回 `53100`/`53200` → 507 `STORAGE_FULL`。
  参见 10 章 §F6 与 08 章。

---

## 7. 安全基线（摘要，完整清单见 10 章）

| 约束 | 实现位置 |
|---|---|
| 管理面 API 必须鉴权，无会话/无 CSRF 即拒绝 | `console/api/middleware.py` |
| 设备管理口（Runtime `/v1/*`、Node `/actions/*`）口令缺失时 **fail-closed 拒绝** | `shared/protocols/internal_auth.py` |
| 设备接入必须一次性 Enrollment Token → 换设备凭证 | `console/api/routes/enroll.py` |
| 密钥（模型 API Key 等）AES-256-GCM 加密落库，主密钥只在环境变量 | `console/security/secretbox.py` |
| 容器归属靠 Docker Label 校验，未知 runtime 一律拒绝 | `node/ownership.py` |
| 镜像必须是固定 tag 或 `sha256` digest（禁止 `latest`） | `shared/protocols/images.py` |
| PG 连接：非 localhost 必须 TLS（`sslmode=require` / `verify-ca` / `verify-full`），否则启动 fail-closed | `console/db/dialect/postgres.py` |
| PG 账号最小权限（schema owner + 备份角色，非 superuser）；DSN 口令不进日志/审计（`redact_url`） | 设计 `01_postgresql_migration.md` §8、`shared/protocols/urls.py` |
| Docker API 必须 TLS，拒绝 `docker.sock` 与明文 `http://` | `node/backends.py` |

---

## 8. 本套文档的阅读顺序

| 顺序 | 文件 | 什么时候看 |
|---|---|---|
| 1 | `01_prerequisites.md` | 装机器、拉镜像、规划目录 |
| 2 | `02_console.md` | 部署 Console（最核心） |
| 3 | `03_frontend.md` | 部署前端 + nginx |
| 4 | `04_node_supervisor.md` | 部署 2 个 Node |
| 5 | `05_runtime.md` | 部署 3 个 Runtime 并注册上线 |
| 6 | `06_registration_walkthrough.md` | 端到端跑一遍（含实测输出） |
| 7 | `07_config_secrets.md` | 配模型 / MCP / 企微 / 密钥 |
| 8 | `08_operations.md` | 备份、升级、日志、监控 |
| 9 | `09_troubleshooting.md` | 出问题时 |
| 10 | `10_security_checklist.md` | 上线前逐项打勾 |
| 11 | `11_sqlite_to_pg_migration.md` | 从 v1.0 SQLite 存量库迁移到 PG |

---

## 代码依据

- 服务与端口：`deploy/docker-compose.yml`
- 数据库服务与初始化：`deploy/docker-compose.yml`（`postgres` 服务）、`deploy/postgres/initdb/01_extensions.sql`
- PG 启动预检/错误码/容量告警：`console/db/dialect/postgres.py`
- 在线备份（`pg_dump`/`pg_restore`）：`console/db/backup.py`
- 客户端 PG 版本：`deploy/Dockerfile.console`（`--build-arg PG_MAJOR`，默认 16）
- 镜像与安全基线：`deploy/Dockerfile.console`、`deploy/Dockerfile.runtime`、`deploy/Dockerfile.node`
- Console 配置项：`console/config.py`
- 控制通道路径与鉴权：`console/api/routes/control.py`、`shared/protocols/envelope.py`
- 内部管理口鉴权：`shared/protocols/internal_auth.py`
- 存储阈值：`console/config.py`（`min_free_disk_bytes`）、`console/db/storage.py`（`FA_MIN_FREE_DISK_MB`）
