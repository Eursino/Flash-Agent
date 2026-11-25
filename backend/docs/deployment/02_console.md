# 02 · Console 部署

Console 是整个系统的单点：管理面 API、SQLite、WSS 控制面、审计与备份都在这里。

- 单实例部署（SQLite 只允许一个写入者），**不要水平扩容**
- 数据库必须落在本地持久盘
- 主密钥必须由部署方从容器外注入（SEC-004）

---

## 1. 构建镜像

### 1.1 标准构建（需要能访问 Docker Hub 拉 `python:3.13-slim`）

```bash
cd backend/flash-agent-backend
docker build -f deploy/Dockerfile.console -t flash-agent-console:0.1.0 .
```

镜像特征（来自 `deploy/Dockerfile.console`）：

| 项 | 值 |
|---|---|
| 基础镜像 | `python:3.13-slim` |
| 用户 | `flashagent`（uid/gid **10001**，非 root） |
| 工作目录 | `/app` |
| 预建目录 | `/data`（数据库/备份）、`/workspace/backups` |
| 默认环境 | `FA_ENV=development`、`FA_DATABASE_URL=sqlite:////data/flash_agent_console.db`、`FA_BACKUP_DIR=/data/backups` |
| 监听 | `uvicorn console.main:app --host 0.0.0.0 --port 8000 --proxy-headers` |
| 健康检查 | `GET /health` |

Console 镜像同时被 Mock LLM / Mock MCP 复用（只换 `command`）。
Docker Hub 不可达时的替代构建方式见 `01_prerequisites.md` §4。

### 1.2 启动方式（compose）

```bash
cd backend/flash-agent-backend
cp deploy/.env.example deploy/.env          # 见 §3 填写
docker-compose -f deploy/docker-compose.yml up -d
docker-compose -f deploy/docker-compose.yml ps
```

Console 容器的入口脚本是 `deploy/entrypoint-console.sh`，它做四件事：

0. **检查热库存储类型**（`python -m console.db.fsguard`）——热库在 NFS/SMB/FUSE 等网络盘上
   直接退出，连迁移都不写网络盘（见 §4.1）
1. 执行 Alembic 迁移到 head（幂等：`alembic upgrade head`）
2. 幂等引导角色 + 初始管理员
3. `exec uvicorn ...` 启动 API（启动事件里再校验一次存储类型）

**迁移失败则容器直接退出**，不会带着半迁移的库对外服务。

实测启动日志（本次验证，`table_count` 见 §6）：

```
[entrypoint] 检查热库存储类型（本地盘硬约束）...
[fsguard] OK 热库路径=/data/flash_agent_console.db 文件系统=ext2/ext3/ext4 (f_type=0x0000ef53)
[entrypoint] 执行数据库迁移...
INFO  [alembic.runtime.migration] Running upgrade  -> 0001_initial, 0001 — Console SQLite DDL 基线（25 张 fa_ 表）
INFO  [alembic.runtime.migration] Running upgrade 0001_initial -> 0002_user_sessions, 0002 — 服务端会话表 fa_user_sessions
INFO  [alembic.runtime.migration] Running upgrade 0002_user_sessions -> 0003_control_plane, 0003 — M2 控制面
INFO  [alembic.runtime.migration] Running upgrade 0003_control_plane -> 0004_m3_resources, 0004 — M3 资源与 P1
INFO  [alembic.runtime.migration] Running upgrade 0004_m3_resources -> 0005_artifact_status, 0005 — Artifact 草稿/发布状态
迁移完成：roles_created=6 admin_created=True admin=admin
[entrypoint] 启动 Console API...
INFO:     Application startup complete.
```

---

## 2. 环境变量完整清单

「必填」= 缺失会导致启动失败或功能不可用（含安全上不可接受）。

### 2.1 基础

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_ENV` | 建议 | `development` | `production`/`prod` 会触发**安全强校验**：拒绝 `dev-only`/`insecure` 的会话密钥、要求 `FA_COOKIE_SECURE=true`，并关闭 `/docs`、`/redoc`、`/openapi.json` |
| `FA_LOG_LEVEL` | 否 | `INFO` | 日志级别 |
| `FA_MAX_REQUEST_BODY_BYTES` | 否 | `1048576` | 单请求体上限（1 MiB） |

### 2.2 存储

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_DATABASE_URL` | **是** | `sqlite:///./var/flash_agent_console.db` | 容器内应为 `sqlite:////data/flash_agent_console.db`（4 个斜杠 = 绝对路径） |
| `FA_BACKUP_DIR` | **是** | `./var/backups` | 容器内应为 `/data/backups`，**与库同卷** |
| `FA_MIN_FREE_DISK_BYTES` | 否 | `52428800`（50 MiB） | `/ready` 就绪阈值 + 备份前空间闸门 |
| `FA_MIN_FREE_DISK_MB` | 否 | `64` | **写请求**空间预检阈值（MB，独立于上一项） |
| `FA_STORAGE_GUARD_ENABLED` | 否 | `true` | 写前空间预检开关；仅排障时临时关停 |
| `FA_DB_FS_GUARD_ENABLED` | 否 | `true` | **启动期存储类型守卫**：热库所在文件系统为 NFS/SMB/FUSE/Ceph/Lustre… 时**拒绝启动**（fail-closed，见 §4.1）。仅供确认安全的特殊环境（如本地 fuse-overlayfs）排障关闭，置 `0` 会打印 WARNING。空值或无法识别的值按**开启**处理（打印 WARNING，不再在配置加载期崩进程） |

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
| `FA_ALLOWED_ORIGINS` | **是** | `http://localhost:5173,http://localhost:8000` | 允许的前端 Origin（逗号分隔）。**写请求的 Origin 校验**与 CORS 都用它 |
| `FA_LOGIN_RATE_LIMIT_WINDOW` | 否 | `300` | 登录失败计数窗口（秒） |
| `FA_LOGIN_RATE_LIMIT_MAX` | 否 | `5` | 窗口内最大失败次数，超出返回 `429 RATE_LIMITED` |

### 2.4 引导 / 主密钥

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_BOOTSTRAP_ADMIN_USERNAME` | 建议 | 空 | 首次引导的管理员名（实测 `admin`） |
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
| `FA_RUNNER_MODE` | 否 | `flash` | `flash` / `native` |

### 2.7 诊断（一般不需要改）

| 变量 | 默认 | 说明 |
|---|---|---|
| `FA_WRITE_GATE_TIMEOUT_MS` | `6000` | 进程内写闸等待预算（毫秒，100~600000）。**仅用于慢速本地盘调优，不构成对 NFS 的支持**（机理见 §4.1）；超出范围按边界裁剪并告警，非法值（含 `inf`/`nan` 等非有限值）回落 6000 |
| `FA_GATE_SLOW_WARN` | `2.0` | 写闸持有超过该秒数时打印慢事务告警 |
| `FA_TOUCH_GATE_TIMEOUT` | `0.2` | 会话活跃时间写的非阻塞等待上限 |
| `FA_DB_GATE_DEBUG` | `0` | 设为 `1` 打印写闸调试日志 |
| `FLASH_AGENT_DB_TRACE` | `0` | 设为 `1` 打印 SQL 追踪（**含敏感数据，生产禁用**） |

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

## 4. SQLite 持久卷

```yaml
services:
  console:
    volumes:
      - console-data:/data     # 库 + 备份都在这里
    tmpfs:
      - /tmp                   # 临时目录走内存，避免落盘残留
volumes:
  console-data:
```

要点：

1. **禁止把 `/data` 放在 NFS/SMB/云盘多挂载**：SQLite WAL 依赖本地文件锁，网络盘会导致
   `database is locked` 甚至库损坏。这是硬约束，不是建议。
2. 备份目录 `FA_BACKUP_DIR` 与库**同卷**，并额外做异地同步（见 08 章）。
3. 卷内关键文件：`flash_agent_console.db`、`flash_agent_console.db-wal`、`flash_agent_console.db-shm`。
   备份/恢复时三个文件要一起考虑（在线备份 API 会处理，手工拷文件不行）。

检查卷：

```bash
docker volume inspect flash-agent_console-data
docker exec flash-agent-console-1 ls -la /data
```

### 4.1 硬约束的由来：2026-11-21 测试服务器事故（Console 热库放 NFS 上）

人类在测试服务器部署 `6edca1ce` 版本时发生事故，现象与结论：

1. Console 的 `/data` 实际落在 **NFS** 上，真实并发写流量（心跳 + 配置下发 + L1~L4 派发）；
2. 同一次写入在 NFS 上实测约 **2.8s**，本地盘约 **0.3s**（约 10 倍）；
3. 写事务在进程内写闸（`console/db/base.py`）排队，累计等待击穿 **6s 写闸预算**，日志出现
   `write gate timeout`，holder 栈为
   `db/base.py:331 <- db/base.py:431 <- control/plane.py:408`（ACK 写事务）与
   `db/base.py:331 <- db/base.py:431 <- control/hub.py:285`（入站消息/心跳写事务）；
4. 写闸超时逐次抛错 → **control plane tick 失败** → Console `/ready` 不再健康，L1~L4 全部超时；
5. 回滚旧版 `0.1.0` 后，同一个 NFS 上跑了 17h 零错误 —— 旧版没有写闸、写路径也更轻。

**所以：旧版能跑 ≠ 新版能跑。** 网络盘的延迟与锁语义不满足 SQLite WAL 的假设，
这不是"慢一点"的量级问题：调大 `FA_WRITE_GATE_TIMEOUT_MS` 只会把故障从
"写闸超时"变成"请求长时间挂起"，正确的解只有一个 —— 热库放本地盘。

新版本对此是 **fail-closed**（不允许"带病启动"）：

| 环节 | 行为 |
|---|---|
| 容器 entrypoint（迁移之前） | **仅 SQLite 方言**：`python -m console.db.fsguard --database-url "$FA_DATABASE_URL"`（由**容器内** shell 展开），网络盘直接退出，**不会先把库/迁移写到网络盘**；PG 方言跳过（见下「方言口径」） |
| uvicorn 启动（lifespan） | 再校验一次（SQLite = 存储守卫、PG = 连通性/版本/扩展/TLS/head 预检），失败即 `Application startup failed`（容器退出，不会半死不活） |
| `scripts/migrate_and_bootstrap.py` | 迁移脚本自身也先做同一次 SQLite 存储检测（`docker run <image>`、k8s、人工执行等绕过 entrypoint 的路径同样拦住）；PG 方言下跳过该检测（PG 预检在 lifespan） |
| 判定依据 | `statfs(2)` 的 `f_type`：NFS `0x6969`、SMB/CIFS（`0xFF534D42`/`0xFE534D42`/`0x517B`）、FUSE `0x65735546`、Ceph `0x00C36400`、Lustre `0x0BD00BD0`、AFS、9P、CODA、GPFS、NCP；集群文件系统 OCFS2 同样拒绝 |
| URL 解析 | 按 SQLAlchemy/pysqlite 真实语义解析（绝对/相对/`file:` URI/`sqlite+pysqlite`），解析不了即 **fail-closed**（见 §4.3） |
| 未知类型 | 按本地盘放行（Linux 本地文件系统无法穷举，只能显式列出已知网络盘） |
| 逃生阀 | `FA_DB_FS_GUARD_ENABLED=0`（默认 `true`），启动打印 WARNING；只在确认安全的特殊环境（如本地 `fuse-overlayfs`）用。WARNING / `SKIP` 行里的 URL 已脱敏（抹掉 userinfo 与查询串），不会把 DSN 口令写进日志 |

#### 方言口径（v1.1：fsguard 仅 SQLite 生效）

PG 是 v1.1 的唯一发布目标，而存储守卫只对 SQLite 热库（WAL + 本地文件锁）有意义。
因此 **`FA_DATABASE_URL` 的 scheme 决定是否跑 fsguard**（`deploy/entrypoint-console.sh`
与 `scripts/migrate_and_bootstrap.py` 同口径：scheme 以 `sqlite` 开头才跑）：

| `FA_DATABASE_URL` | entrypoint / 迁移脚本 | 谁做 fail-closed 预检 |
|---|---|---|
| `sqlite://…` / `sqlite+pysqlite://…` | 跑 `python -m console.db.fsguard`（行为与 v1.0 完全一致） | fsguard（存储类型 + 版本/写闸） |
| `postgresql+psycopg://…` | 打印 `[entrypoint] 方言非 SQLite：跳过 fsguard…` 后直接进入迁移 | `console.db.dialect.postgres` 的 `profile.verify_startup`（连通性 / 服务端版本 / `vector` 扩展 / TLS / alembic head / 只读副本），在 uvicorn lifespan 启动期 fail-closed |

> 旧行为（v1.1 早期提交）：entrypoint 无条件跑 fsguard → PG DSN 被判成「非 SQLite 方言」
> 直接 `exit 1`，Console 容器**永远起不来**（迁移脚本同样会 `exit 2`）。排查 PG 部署启动失败时，
> 若日志出现 `[fsguard] ERROR … 仅支持 SQLite`，说明跑的是旧镜像。

错误信息会直接指出文档位置与处理办法，形如：

```
[fsguard] ERROR Console 热库位于网络文件系统 NFS（path=/data，f_type=0x00006969），拒绝启动。
硬约束：Console 的 SQLite 热库（含 -wal/-shm）必须位于本地持久盘。
...
处理：把 FA_DATABASE_URL 指向本地卷（docker 本地卷 / 宿主机本地目录）后重启。
```

随时可自查（**升级前必做**，见 §4.2/§4.3 的写法与判读口径）：

```bash
docker exec flash-agent-console-1 sh -c \
  'python -m console.db.fsguard --database-url "$FA_DATABASE_URL"'
# 期望：[fsguard] 校验 URL=sqlite:////data/flash_agent_console.db
#       [fsguard] OK 热库路径=/data/flash_agent_console.db 文件系统=ext2/ext3/ext4 (f_type=0x0000ef53)
```

> **PG 部署的等价自查**：v1.1 发布基线是 PostgreSQL，fsguard 只认 SQLite（手动对 PG DSN
> 跑上面这条会 `exit 1`，这是工具的方言契约，不是故障）。PG 侧的自查看 `GET /ready` 的
> `database` 块与启动日志的 `storage_profile=postgresql / schema_version=…`；预检不过时
> 容器会启动失败并在日志给出 `verify_startup` 的失败项（连通性/版本/`vector` 扩展/TLS/head）。

> 允许放网络盘的东西：**备份产物**。在线备份 API 导出的 `.db` 是普通文件快照，放 NFS/对象存储没问题
> （见 08 章 §1）。不允许的是 **热库本身**以及它的 `-wal`/`-shm`。

### 4.2 升级前存储自查：怎么执行、怎么判读（MAJOR-01 修正）

**变量必须在容器内展开。** `FA_DATABASE_URL` 只存在于容器环境里；写成
`docker exec … --database-url "$FA_DATABASE_URL"` 时，**宿主机 shell** 先展开它 —— 宿主机没有这个
变量，于是传入空串，守卫探测不到任何路径。旧版对空串只打印 `SKIP` 且 `exit 0`，所以"自查"看起来
是过了，实际上什么都没检查（复审 MAJOR-01）。三种写法对照：

```bash
# ✅ 正确：交给容器内的 sh 展开（在宿主机执行这条）
docker exec flash-agent-console-1 sh -c \
  'python -m console.db.fsguard --database-url "$FA_DATABASE_URL"'

# ✅ 正确：把路径写死成与 compose 一致的值（与 §4 的 /data 一致）
docker exec flash-agent-console-1 \
  python -m console.db.fsguard --database-url sqlite:////data/flash_agent_console.db

# ❌ 错误：宿主机先展开 → 传空串（旧文档的写法，不要再用）
docker exec flash-agent-console-1 python -m console.db.fsguard --database-url "$FA_DATABASE_URL"
```

**输出判读（SKIP ≠ 通过）：**

| 输出 | 退出码 | 含义 | 处置 |
|---|---|---|---|
| `[fsguard] 校验 URL=sqlite:////data/…` + `[fsguard] OK 热库路径=… 文件系统=<本地盘> (f_type=…)` | 0 | **通过**：URL 取到了，探测目录是本地盘 | 继续升级 |
| `[fsguard] SKIP … (in-memory-sqlite)（内存库豁免…）` | 0 | **未通过**：URL 指向内存库（`sqlite://` / `:memory:` / `mode=memory`），生产环境必须是文件库 | 修正 `FA_DATABASE_URL` 后重跑 |
| `[fsguard] ERROR …`（"URL 为空" / "网络文件系统 NFS" / "不是合法的数据库 URL" …） | 1 | **未通过**：URL 为空/非法，或热库确实落在网络盘 | 按 §4 把热库挪到本地盘 / 修正 URL 后重跑 |

**判断"自查真的执行了"的三条硬指标**（缺一即视为没执行，不要看退出码就放心）：

1. 输出里有 `校验 URL=`，且**不是** `校验 URL=<空>` —— 证明变量在容器内被取到了；
2. 输出里有 `OK` / `SKIP` / `ERROR` 三者之一 —— 证明守卫真的跑完了；
3. `热库路径=` 与预期一致（compose 的 `/data` + 库文件名），`文件系统=` 是本地盘。

> 空 URL 现在是 `ERROR` + `exit 1`（旧版的"空串静默 SKIP + exit 0"已修掉），照抄旧命令会当场失败；
> 但仍请用上面的正确写法，免得把"因为失败才发现"当成日常。

### 4.3 `FA_DATABASE_URL` 的写法：守卫按真实语义解析（MAJOR-02 修正）

守卫不是按字符串前缀猜路径，而是按 SQLAlchemy/pysqlite 的**真实语义**解析出库文件后，
再探测它所在目录：

| 写法 | 实际探测的目录 |
|---|---|
| `sqlite:////data/flash_agent_console.db` | `/data`（**推荐**：绝对路径） |
| `sqlite:///./var/flash_agent_console.db` | 当前工作目录下的 `var/`（容器内即 `/app/var`） |
| `sqlite:///file:/data/flash_agent_console.db?uri=true` | `/data`（SQLite `file:` URI 形式） |
| `sqlite:///file:///data/x.db?uri=true` | `/data`（空 authority） |
| `sqlite:///file://localhost/data/x.db?uri=true` | `/data`（localhost authority） |
| `sqlite:///file:rel/x.db?uri=true` | `$CWD/rel`（相对 URI） |
| `sqlite+pysqlite:////data/x.db` | `/data`（显式驱动） |

内存库属于**显式豁免**（没有磁盘文件可探测）：`sqlite://`、`sqlite:///:memory:`、
`sqlite:///file::memory:?cache=shared&uri=true`。生产环境**不要**用内存库。

其余情况一律 **fail-closed 拒绝启动**：空 URL、URL 语法非法、非 SQLite 方言、
`file:` URI 的 authority 不是空/localhost、`file:` URI 解析不出路径。
旧实现只认 `sqlite:///` 前缀，`sqlite:///file:/…?uri=true` 会被判成"内存/非 sqlite"而放行，
探测的却是容器当前工作目录（本地 overlay）——真实库在网络盘上也照放（复审 MAJOR-02）。

---

## 5. Alembic 迁移

迁移链（HEAD 共 6 个版本，跑完 **29 张表**）：

| revision | 内容 |
|---|---|
| `0001_initial` | DDL 基线（25 张 `fa_` 表） |
| `0002_user_sessions` | 会话表 `fa_user_sessions` |
| `0003_control_plane` | 控制面：配置应用状态 + 控制消息去重表 |
| `0004_m3_resources` | 灰度发布表 + 审计追加保护 + 指标索引 |
| `0005_artifact_status` | Artifact 草稿/发布状态 |
| `0006_channel_runtime_scope` | Channel 的 Runtime 归属 |
| `0007_confirmations` | SEC-007 高风险操作二次确认凭据 |

### 5.1 正常路径

容器入口已自动执行，无需手工操作。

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

> 迁移脚本**自身**先做一次存储检测（不依赖 entrypoint 是否被执行）：热库在网络盘/URL 为空时
> 打印 `[fsguard] ERROR …` 并以 **exit 2** 退出，**不会先迁移写盘**。变量同样要在容器内展开
> （`sh -c`），原因见 §4.2 —— 宿主机先展开会得到空串。

### 5.3 迁移与就绪的关系

`/ready` 会检查表数量，不足时返回 **503 `status=migrating`**，编排器据此不接流量。
因此「容器起来了但 `/ready` 一直 503」通常就是迁移没跑完/失败。

---

## 6. 健康检查端点

| 端点 | 用途 | 正常返回 |
|---|---|---|
| `GET /health` | 存活探针 | `200 {"status":"ok","version":"0.1.0"}` |
| `GET /ready` | 就绪探针（PRAGMA、表数量、磁盘） | `200`，见下 |

实测 `/ready`（本次验证）：

```json
{
  "status": "ok",
  "version": "0.1.0",
  "database": {
    "journal_mode": "wal",
    "synchronous": 2,
    "foreign_keys": 1,
    "busy_timeout": 250,
    "user_version": 5,
    "table_count": 28
  },
  "storage": {
    "path": "/data/flash_agent_console.db",
    "free_bytes": 12916625408,
    "min_free_bytes": 52428800,
    "writable": true,
    "guard_enabled": true
  }
}
```

`/ready` 返回 503 的三种情况：

| `status` | 含义 | 处理 |
|---|---|---|
| `migrating` | 表数量少于期望（迁移未完成） | 执行 §5.2 |
| `storage_full` | 可用空间低于 `FA_MIN_FREE_DISK_BYTES` | 清理空间（见 08 章） |
| `unavailable` | 数据库不可用（只给出异常类名，不泄露堆栈） | 看容器日志 |

> `table_count` 的判断是**下限**判断（`len(tables) < EXPECTED_TABLES` 才 503），
> 代码常量当前是 27，而完整迁移链产出 28 张表 —— 多的那张不会让就绪失败。
> 运维上请以「`user_version=5` 且 `table_count=28`」为"迁移到头"的判据。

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

---

## 8. 初始管理员安全创建

`scripts/migrate_and_bootstrap.py` 是幂等的：已存在同名管理员时不会重置口令。

推荐流程：

```bash
# 1) 生成一次性强口令（不要写进仓库/工单）
ADMIN_PW="$(openssl rand -base64 24)"

# 2) 首次启动时通过环境注入（compose 已支持）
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
# 1) 容器健康
docker-compose -f deploy/docker-compose.yml ps

# 2) 存活 + 就绪（宿主机执行；若你在别的容器里执行请见 00 章 §3 说明）
curl -s http://127.0.0.1:18000/health
curl -s http://127.0.0.1:18000/ready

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

- 全部环境变量默认值与校验：`console/config.py`
- 入口脚本：`deploy/entrypoint-console.sh`
- 迁移：`console/migrations/versions/0001..0005`、`scripts/migrate_and_bootstrap.py`
- 角色初始化：`console/db/bootstrap.py`、`shared/protocols/roles.py`
- 主密钥加载与轮换约束：`console/security/secretbox.py`
- 会话/CSRF/Origin 校验：`console/api/middleware.py`、`console/api/routes/auth.py`
- 健康/就绪探针：`console/api/routes/health.py`
- 磁盘阈值：`console/config.py`（`min_free_disk_bytes`）、`console/db/storage.py`（`FA_MIN_FREE_DISK_MB`）
- 存储类型守卫（NFS/SMB/FUSE 拒绝启动）：`console/db/fsguard.py`、`console/main.py`（lifespan）、`deploy/entrypoint-console.sh`
- 写闸预算：`console/db/base.py`（`FA_WRITE_GATE_TIMEOUT_MS`，默认 6000ms）
