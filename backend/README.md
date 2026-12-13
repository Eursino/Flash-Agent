# flash-agent-backend

FlashAgent 后端仓库：**Console API**（FastAPI + PostgreSQL 16/pgvector）、**Runtime**（flash 执行内核）、**Node Supervisor**。
需求基线：`FA-PRD-SRS-001 v1.0`（`/opt/data/projects/flash-agent/docs/requirements.md`）。

## 项目上下文

- 需求基线：`/opt/data/projects/flash-agent/docs/requirements.md`（FA-PRD-SRS-001 v1.0）
- 开发计划：`/opt/data/projects/flash-agent/docs/FlashAgent_DevelopmentPlan_v1.0.md`
- v1.0 历史 DDL（SQLite，已退役，仅供存量迁移对照）：`/opt/data/projects/flash-agent/docs/FlashAgent_Console_SQLite_schema_v1.sql`
- 上游基线：`/opt/data/projects/flash-agent/upstream/UPSTREAM.md`（nanobot Commit 607de63f，只读）
- 工程日志：`/opt/data/projects/flash-agent/docs/project_engineering_log.md`

## 目录结构

```
console/            Console API（FastAPI）
  api/              路由 / 依赖 / 中间件 / 错误与契约模型
  db/               SQLAlchemy 2 模型、方言 profile（PG 启动预检/错误码/容量）、在线备份、引导数据
  migrations/       Alembic（0001 = 25 表基线；0014 = 备份元数据，head）
  security/         Argon2id、会话 Cookie/CSRF、RBAC+scope、登录限流
  services/         认证 / 运行时 / 配置中心 / 备份 / 审计
runtime/            FlashAgent Runtime（flash 执行内核）
  flash_runner.py   确定性执行循环（预算、工具批次、终止状态）
  budget.py         StrictModelBudget（Provider 请求边界计数）
  modes.py          direct / fast_tool / complex 策略与硬上限
  tool_selector.py  按任务/授权筛选 MCP 工具（FR-010）
  trace.py          TTFT / TTFV / 总耗时 / model_calls / tool_rounds
  provider.py       OpenAI 兼容客户端（流式）+ 测试用 ScriptedProvider
  mcp_client.py     MCP HTTP JSON-RPC 客户端（tools/list、tools/call）
  compat/           nanobot 兼容隔离层（native 回退，惰性导入）
  runner_factory.py flash / native 切换与回退
  service.py        Runtime HTTP 服务（/health、/ready、/v1/execute）
node/               Node Supervisor（白名单动作、重启阶段、无 docker.sock）
shared/protocols/   API/WSS/配置 Schema 单一契约源（角色、信封、配置 Schema）
mocks/              Mock LLM（OpenAI 兼容）与 Mock MCP（只读+写工具）
deploy/             Dockerfile.console / Dockerfile.runtime / Dockerfile.node + compose
scripts/            迁移引导、OpenAPI 导出、compose 冒烟
tests/              单测与集成测试（pytest）
docs/               兼容矩阵、DDL 基线副本、OpenAPI 契约副本、验收证据
```

## 本地开发

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env            # 修改 FA_SESSION_SECRET / 管理员口令；PG 变量以 deploy/.env.example 为准

# 需要 PostgreSQL 16 + vector 扩展（compose 里有 postgres 服务；外部实例先建库并执行
#   CREATE EXTENSION IF NOT EXISTS vector;）
export FA_DATABASE_URL='postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require'

# 迁移 + 引导（幂等；只接受 postgresql 方言，sqlite:// 会被拒绝）
.venv/bin/python scripts/migrate_and_bootstrap.py \
  --database-url "$FA_DATABASE_URL" \
  --admin-username admin --admin-password '<AdminPassword>'

# 启动 Console
.venv/bin/uvicorn console.main:app --reload --port 8000

# 测试（全量）
.venv/bin/python -m pytest
```

存量 v1.0 SQLite 库**不在这里启动**：用 `scripts/migrate_sqlite_to_pg.py` 离线导入 PG，
流程见 `docs/deployment/11_sqlite_to_pg_migration.md`。

开发期一律使用 Mock：`mocks/mock_llm.py`（8090）、`mocks/mock_mcp.py`（8091）。
**禁止**在开发/测试中调用真实外部 LLM 或企微服务。

## Docker Compose（Dev，全 Mock）

v1.1 拓扑：**PostgreSQL 16 + pgvector（compose 服务 `postgres`）** + Console + Mock；
SQLite 已退役，compose 里没有任何 SQLite 默认值。

```bash
cd deploy
# 必填（compose 用 ${VAR:?} 强制注入，缺失直接报错）：
#   FA_MASTER_KEY / FA_PG_PASSWORD（--profile full 还要求 FA_RUNTIME_INTERNAL_TOKEN / FA_NODE_ACTION_TOKEN）
export FA_MASTER_KEY='<openssl rand -base64 48>'
export FA_PG_PASSWORD='<openssl rand -hex 24>'

docker compose up -d --build                     # postgres + console + mock-llm + mock-mcp
docker compose --profile full up -d --build      # 追加 runtime + node

# 端口：console 18000 / mock-llm 18090 / mock-mcp 18091 / runtime 18080 / node 18092
# postgres 5432 只在 compose 内网（expose，不发布到宿主机）；本机排查用
#   docker exec -it flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB"
curl http://127.0.0.1:18000/ready
```

- `postgres` 服务默认用 `dockerproxy.net/pgvector/pgvector:pg16`（`FA_PG_IMAGE` 可覆盖），数据落在命名卷 `postgres-data`（**必须本地盘**，
  不要放 NFS/SMB）；首次初始化执行 `deploy/postgres/initdb/01_extensions.sql`
  （`CREATE EXTENSION IF NOT EXISTS vector`）。缺扩展 / 版本 < 15 / 未迁移到 head 时，
  Console 启动预检一律 fail-closed。
- Console 的 `FA_DATABASE_URL` 由 `FA_PG_USER` / `FA_PG_PASSWORD` / `FA_PG_DB` 拼出
  （compose 不支持嵌套插值）。开发内网走明文，靠 `FA_ALLOW_INSECURE_PG=1`（启动打印 WARNING）；
  生产/外部 PG 必须 `sslmode=require` 且 `FA_ALLOW_INSECURE_PG=0`。
- `console-data` 卷**只放备份产物**与运行期临时文件（PG 数据在 `postgres-data`）；
  备份产物可异地同步，库与备份分卷是有意为之。

安全基线：三个业务镜像均以 uid/gid 10001 非 root 运行、`cap_drop: ALL`、
`no-new-privileges`；`postgres` 服务同样 `no-new-privileges` + `cap_drop: ALL`
（只加回 entrypoint 降权所需的 5 个能力），且 5432 不发布到宿主机；
Runtime 只挂载 `/data`、`/workspace`，**不挂载 docker.sock**；
Node 通过 `FA_NODE_DOCKER_API`（Docker API over TCP）操作容器，未配置时拒绝容器动作。

Docker API 需要 mTLS 时，compose 的 `node` 服务已透传 `FA_NODE_DOCKER_TLS_CA/CERT/KEY`
并把宿主证书目录（`FA_NODE_DOCKER_TLS_DIR`，默认 `deploy/docker-tls/`）只读挂到容器内
`/etc/docker/tls`（变量见 `deploy/.env.example`，证书生成与防火墙收敛见
`docs/deployment/04_node_supervisor.md` §4）。材料缺失/损坏时 `GET /ready` 返回
`status=degraded` 且容器健康检查转为 `unhealthy`，**不会静默 healthy**。

## 关键设计

### 预算与终止状态（FR-002/004/005/006）

| 模式 | max_model_calls | max_tool_rounds | max_recovery_calls | 工具 |
|---|---|---|---|---|
| `direct` | 1（硬上限） | 0 | 0 | 不下发 Schema，`tool_choice=none` |
| `fast_tool` | 2（硬上限） | 1（硬上限） | 0（默认） | 首轮可调，回填后禁新工具 |
| `complex` | 6（可覆盖，≤16） | 4（可覆盖，≤8） | 1（可覆盖） | 多批次 |

- 计数发生在**请求发出之前**（reserve → commit），恢复类请求同时消耗
  `model_calls` 与独立的 `recovery_calls`；`assert_physical_consistency()` 检测隐式越界。
- 预算/轮次耗尽 → `state=incomplete` + `stop_reason=budget_exhausted|tool_budget_exhausted`，
  `user_message` 给出用户可见说明，**不返回 completed**。

### 认证与授权（SEC-001/002/006）

- Argon2id（m=64MiB, t=3, p=4）；密码策略 12 位 + 至少三类字符。
- 服务端会话（`fa_user_sessions`，只存 token SHA-256）：HTTP-only + Secure + SameSite=Lax Cookie；
  CSRF 采用 double-submit（`fa_csrf` + `X-CSRF-Token`），并对写操作校验 `Origin`。
- 6 角色 × 资源 scope 双重校验：路由层校验动作权限，服务层再按 runtime/group 范围校验；
  非全局用户只能看到授权范围内的 Runtime。
- 登录失败限流（默认 5 次 / 300 秒，进程内滑动窗口；多实例需替换为共享存储）。

### 数据库（B-01）

- **PostgreSQL 16 + pgvector 是唯一引擎**，SQLite 运行时已退役：`console/config.py` 只接受
  `postgresql` 方言（fail-closed），`scripts/migrate_and_bootstrap.py` 的
  `SUPPORTED_BACKENDS` 只剩 `postgresql`，`FA_DATABASE_URL` **没有默认值**（缺失/非 PG 时
  容器入口 `deploy/entrypoint-console.sh` 以 exit 2 拒绝启动）。
- DSN 形态：`postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require`
  （驱动 `psycopg[binary]>=3.2`）；生产/测试服务器口令只经 secret/env 注入。
- 启动预检 `console/db/dialect/postgres.py`：连通性、`server_version_num >=`
  `FA_PG_MIN_SERVER_VERSION`（默认 15）、必需扩展 `vector`（`FA_PG_REQUIRED_EXTENSIONS`）、
  alembic head（`FA_PG_ALLOW_MIGRATIONS_PENDING`）、`pg_is_in_recovery()=false`、
  `synchronous_commit=on`、非 localhost 强制 `sslmode=require|verify-ca|verify-full`
  （逃生阀 `FA_ALLOW_INSECURE_PG=1` 仅测试用，并打 WARNING）——任一不满足即 fail-closed。
- 错误码映射：`53100`/`53200` → 507 `STORAGE_FULL`；`53300`/`55P03`/`57014`、
  `57P03`/`08xxx`、`40001`/`40P01`（有界重试耗尽）→ 503。PG 模式**不做写前空间阻断**
  （`FA_MIN_FREE_DISK_BYTES` 只作告警/就绪阈值）。
- 版本事实源是 `alembic_version`（不再有 SQLite 的 `user_version`）；迁移链 0001→0014，
  head = `0014_backup_metadata`。`/ready` 的 `table_count` 是**下限**判断（`EXPECTED_TABLES=29`）。
- 备份：在线 API 走 `pg_dump --format=custom` → `pg_restore --list` 校验 → 需要时
  `pg_restore` 到**全新空库**；产物在 `FA_BACKUP_DIR`（compose 里是 console-data 卷）。
  镜像内置 PGDG `postgresql-client-16`（构建参数 `PG_MAJOR`），客户端大版本须 ≥ 服务端。
- 存量 v1.0 SQLite 库：`scripts/migrate_sqlite_to_pg.py`
  （`--upgrade-source` / `--dry-run` / `--resume` / `--fresh` / `--verify-only` /
  `--rollback --yes` / `--force-rollback` / `--allow-empty-json`），源库只读；
  `-wal` 未 checkpoint 时所有模式 fail-closed（先停 Console 或
  `PRAGMA wal_checkpoint(TRUNCATE)`）。完整流程见 `docs/deployment/11_sqlite_to_pg_migration.md`。

### nanobot 兼容（A-01/A-02）

- 锁定 Commit `607de63f`，**上游目录只读**，无任何补丁（见 `docs/compat_matrix.md` §9.3）。
- native 模式惰性导入 nanobot（未安装则 `RunnerUnavailable`，由 RunnerFactory 回退 flash，
  结果 metadata 记录 `fallback_from` / `fallback_reason`，不隐藏降级）。
- 上游 `stop_reason=max_iterations` 映射为 `incomplete/budget_exhausted`（上游无该状态）。

## 已知限制 / 后续

1. M2/M3 已实现：WSS 控制通道、配置双阶段应用、遥测批量上报、Supervisor/Node 与 Console 的命令闭环、
   Operation/Test Job、灰度发布与 Artifact 草稿/发布（详见 `docs/m2_acceptance.md`、工程日志）。
2. 写工具审批流：MCP 侧拒绝 + 只读限制 + `business_write` 需审批标识已落地；完整二级人工审批流属后续迭代。
3. 登录限流为进程内实现；多实例部署需替换为共享存储（已在 `docs/repair_log_backend_20261119_1.md` §10.7 登记）。
4. `native` 真实链路：venv 内已安装锁定基线 `nanobot 0.4.1`（`nanobot_ai-0.4.1.dist-info`），
   RunnerFactory 默认仍走 `flash`（零上游运行时依赖），native 通过注入式适配器验证映射契约；
   生产镜像是否启用 native 由 `FA_RUNNER_MODE` 决定。
5. Secret 加密（AES-GCM + HKDF 版本派生）已交付；生产必须通过 `FA_MASTER_KEY` 注入主密钥
   （compose 已用 `${VAR:?}` 强制），轮换见 `.env.example` 注释。
6. MCP 传输只交付 `http`（streamable HTTP）；`stdio` / `sse` 在 Schema 层显式拒绝，
   理由见 `docs/schema_deviations.md`「未交付能力」。
