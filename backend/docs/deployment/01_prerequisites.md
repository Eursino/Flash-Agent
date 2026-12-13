# 01 · 前置条件与镜像获取

本机（编写与验证本套文档的环境）实测参数，可直接作为最低要求参考。

---

## 1. 操作系统与内核

| 项目 | 要求 | 本机实测 |
|---|---|---|
| OS | Linux x86_64 | CentOS 7 系内核 `3.10.0-1160.119.1.el7.x86_64` |
| 内核 | ≥ 3.10（支持 overlay2 / cgroup） | 3.10 ✅ |
| 磁盘 | ≥ 20 GB 可用（镜像 + 卷 + 备份） | — |
| 时区 | 建议 UTC（审计时间戳全部为 UTC） | UTC |

验证：

```bash
uname -a
df -h /var/lib/docker
```

---

## 2. Docker Engine

| 项目 | 要求 | 本机实测 |
|---|---|---|
| Docker Engine | ≥ 24（推荐 26.x） | **26.1.4**（Client 26.1.5） |
| API 版本 | ≥ 1.41（Node 用 HTTP API 操作容器） | **1.45**（最低兼容 1.24） |
| 存储驱动 | overlay2 | overlay2 |
| cgroup | v1 或 v2 均可 | v1 |

```bash
docker version           # 关注 Server.Engine.Version 与 API version
docker info | grep -E "Storage Driver|Cgroup"
```

---

## 3. PostgreSQL 16 + pgvector（v1.1 唯一数据库，必读）

v1.1 起 PostgreSQL 是**唯一**数据库形态（SQLite 运行时已退役）。compose 拓扑自带
`postgres` 服务（默认 `dockerproxy.net/pgvector/pgvector:pg16`，可用 `FA_PG_IMAGE` 覆盖，
数据在命名卷 `postgres-data`），下表同时适用于
「用 compose 自带 PG」与「接外部 PG」两种部署。

| 项 | 要求 | 说明 |
|---|---|---|
| 服务端版本 | ≥ 15（`FA_PG_MIN_SERVER_VERSION` 默认 15），基线 16 | 启动预检读 `server_version_num`，低于阈值 fail-closed |
| 扩展 | `vector`（pgvector） | `FA_PG_REQUIRED_EXTENSIONS` 默认 `vector`，缺扩展拒绝启动 |
| 客户端 | `pg_dump` / `pg_restore` 大版本 ≥ 服务端 | 在线备份进程内直接调用；console 镜像内置 PGDG `postgresql-client-16` |
| 连接 | 非 localhost 必须 TLS：`sslmode=require`（或 `verify-ca`/`verify-full`） | 逃生阀 `FA_ALLOW_INSECURE_PG=1` 仅测试可用，且启动打 WARNING |
| 账号 | 非 superuser：schema owner + 备份角色 | 见设计 `01_postgresql_migration.md` §8 与 10 章 §F3 |
| 存储 | 数据目录必须本地盘 | PG 依赖本地 fsync/文件锁；NFS/SMB/FUSE 有数据损坏风险 |
| 拓扑 | 不接受只读从库 | 启动预检 `pg_is_in_recovery()=true` 直接拒绝 |

compose 自带 PG 的核对：

```bash
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -tAc \
  "SELECT current_setting('server_version'), pg_is_in_recovery(), current_setting('synchronous_commit')"
# 期望：16.x | f | on
docker exec flash-agent-postgres-1 psql -U "$FA_PG_USER" -d "$FA_PG_DB" -tAc \
  "SELECT extname || ' ' || extversion FROM pg_extension WHERE extname = 'vector'"   # 期望非空
```

外部 PG（自建 / 云托管）额外步骤：

```bash
# 1) 建库与账号由 DBA 完成（最小权限：schema owner，不给 superuser/CREATEDB）
# 2) 装扩展（缺 vector 时 Console 直接起不来）
psql "postgresql://<user>:<password>@<host>:5432/<db>?sslmode=require" \
  -c "CREATE EXTENSION IF NOT EXISTS vector;"
# 3) 迁移 + 引导（schema 由 Alembic 建；console entrypoint 启动时也会自动跑一次）
python scripts/migrate_and_bootstrap.py \
  --database-url "postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require" \
  --admin-username admin --admin-password '<AdminPassword>'
```

> **客户端大版本必须 ≥ 服务端**：`pg_dump` 高版本导出的归档低版本 `pg_restore` 读不了。
> console 镜像默认按 `PG_MAJOR=16` 构建；服务端升到 17 时用
> `docker build --build-arg PG_MAJOR=17 -f deploy/Dockerfile.console ...` 同步。
> 客户端来自 PGDG apt 源（默认国内腾讯云镜像 `mirrors.cloud.tencent.com/postgresql/repos/apt`，
> 可用 `PGDG_MIRROR` / `PGDG_KEY_URL` 覆盖），与 `dockerproxy.net/pgvector/pgvector:pg16` 里的
> `vector` 扩展同为受控来源（见 10 章 §F9）。

> 存量 v1.0 SQLite 库**不在这里启动**：用 `scripts/migrate_sqlite_to_pg.py` 离线导入，
> 流程见 `11_sqlite_to_pg_migration.md`。

---

## 4. Docker Compose（宿主无 compose 插件时的实测做法）

**本机没有 compose 插件**：

```bash
$ docker compose version
docker: 'compose' is not a docker command.
$ docker-compose version
docker-compose: command not found
```

### 4.1 做法 A（推荐，本套文档验证所用）：独立二进制 v2.40.3

Compose v2 有独立发布的单文件二进制，命令与 `docker compose` 等价，只是把子命令换成连字符形式。

```bash
# 放到 PATH（示例路径按你的环境调整）
sudo install -m 0755 docker-compose /usr/local/bin/docker-compose
docker-compose version
# 实测输出：Docker Compose version v2.40.3
```

> 本机实际使用的是缓存在 scratch 目录里的同一份二进制：
> `/opt/data/profiles/backend_dev/cache/scratch/docker-compose`（v2.40.3，76 MB）。
> 不需要 compose 插件，`docker-compose` 直接读 `deploy/docker-compose.yml` 即可。

模板中的 `name: flash-agent` 是 **compose 项目名**，决定容器名（`flash-agent-console-1`）、
网络名（`flash-agent_default`）和卷名前缀。想换项目名用 `-p`，它优先级高于文件里的 `name:`：

```bash
docker-compose -p fadoc -f deploy/docker-compose.yml ps    # 项目名 = fadoc
```

> 本次验证就是用 `-p fadoc` 起的独立项目，避免污染已有的 `flash-agent` 容器（实测有效）。

### 4.2 做法 B：安装 compose 插件（需要能访问 Docker Hub / 系统源）

```bash
sudo mkdir -p /usr/local/lib/docker/cli-plugins
sudo curl -SL https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-x86_64 \
  -o /usr/local/lib/docker/cli-plugins/docker-compose
sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
docker compose version
```

---

## 5. 镜像获取：Docker Hub 不可达时的实测约束

### 5.1 国内加速默认值与覆盖入口

本环境 **Docker Hub 直连不可达**，`docker pull` 会挂住而不是立刻报错。v1.4.0 起
`deploy/Dockerfile.*` 与 `deploy/docker-compose.yml` 已把基础镜像、Debian apt、PGDG
key/仓库、pip 索引和 PG 服务镜像全部改为**国内加速默认值**，并保留 ARG / 环境变量覆盖能力。

2026-12-13 本机只读实测（未启动项目容器、未执行完整镜像构建）：

| 源 | ARG / compose 环境变量 | 国内默认值 | 国际源回退值 | 实测 |
|---|---|---|---|---|
| 基础镜像（三个 Dockerfile） | `BASE_IMAGE` / `FA_BASE_IMAGE` | `dockerproxy.net/library/python:3.13-slim` | `python:3.13-slim` | manifest / amd64 manifest / config blob 均 HTTP 200 |
| Debian apt | `APT_MIRROR` / `FA_APT_MIRROR` | `https://mirrors.aliyun.com` | `https://deb.debian.org` | `debian` 与 `debian-security` Release 均 HTTP 200 |
| PGDG key | `PGDG_KEY_URL` / `FA_PGDG_KEY_URL` | `https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc` | `https://www.postgresql.org/media/keys/ACCC4CF8.asc` | HTTP 200，4812 bytes |
| PGDG apt 仓库 | `PGDG_MIRROR` / `FA_PGDG_MIRROR` | `https://mirrors.cloud.tencent.com/postgresql/repos/apt` | `https://apt.postgresql.org/pub/repos/apt` | InRelease / Packages.gz 均 HTTP 200 |
| pip 索引 | `PIP_INDEX` / `FA_PIP_INDEX` | `https://mirrors.aliyun.com/pypi/simple` | `https://pypi.org/simple` | HTTP 200 |
| pip trusted-host | `PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST` | `mirrors.aliyun.com` | 自建 HTTP 索引对应主机（HTTPS 国际源可保持默认） | 三场景 stub pip 干跑 exit 0 |
| compose PG 镜像 | `FA_PG_IMAGE` | `dockerproxy.net/pgvector/pgvector:pg16` | `pgvector/pgvector:pg16` | manifest / amd64 manifest / config blob 均 HTTP 200 |

> `PG_MAJOR`（compose 环境变量 `FA_PG_MAJOR`）保留，默认 16。升级 PG 大版本时需同步修改
> Console 客户端版本与 compose PG 镜像 tag。pip 的 `--trusted-host` 由
> `PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST` 参数化，默认 `mirrors.aliyun.com`；
> 自建 HTTP PyPI 时覆盖为对应主机，HTTPS 国际源保持默认不影响行为。

镜像站选择以实测为准：TUNA 的 PGDG 路径当日返回 HTTP 404，DaoCloud 的 manifest 可达但
config blob 跳转后返回 HTTP 403，因此分别改用腾讯云 PGDG 与 `dockerproxy.net`。完整实测记录、
ARG 覆盖表和语法核对见 `docs/evidence/v14_build_mirrors/`。

**B 类互补：daemon.json registry-mirrors。** 运维也可在 `/etc/docker/daemon.json` 配置：

```json
{
  "registry-mirrors": ["https://dockerproxy.net"]
}
```

修改后执行 `sudo systemctl restart docker`。该配置只影响 Docker Hub 镜像名（例如回退为
`python:3.13-slim` / `pgvector/pgvector:pg16` 时），**不能替代** Dockerfile 内 apt、PGDG、pip
的国内默认值；三类依赖在 `RUN` 内发起请求，仍须由本卡的 ARG 参数化覆盖。

### 5.2 方案 1（推荐用于正式测试服务器）：内部 registry / 镜像中转

在**能访问 Docker Hub 的机器**上构建并推送，测试服务器只拉内部仓库：

```bash
# 构建机（能上网）
cd backend/flash-agent-backend
docker build -f deploy/Dockerfile.console -t registry.internal:5000/flash-agent-console:0.1.0 .
docker build -f deploy/Dockerfile.runtime -t registry.internal:5000/flash-agent-runtime:0.1.0 .
docker build -f deploy/Dockerfile.node    -t registry.internal:5000/flash-agent-node:0.1.0    .
docker push registry.internal:5000/flash-agent-console:0.1.0
docker push registry.internal:5000/flash-agent-runtime:0.1.0
docker push registry.internal:5000/flash-agent-node:0.1.0
```

测试服务器侧把 compose 改成引用内部仓库镜像（不要依赖 `build:`）：

```yaml
services:
  console:
    image: registry.internal:5000/flash-agent-console:0.1.0
    # 删掉 build: 段
```

如果连 registry 都没有，用 `docker save` / `docker load` 搬运 tar：

```bash
# 构建机
docker save flash-agent-console:0.1.0 flash-agent-runtime:0.1.0 flash-agent-node:0.1.0 \
  | gzip > flash-agent-images-0.1.0.tar.gz
# 测试服务器
gunzip -c flash-agent-images-0.1.0.tar.gz | docker load
```

### 5.3 方案 2（本次文档验证实际使用）：以已有镜像为基座做增量构建

当测试服务器上**已经有同版本系列的镜像**、但源码比镜像新（或镜像里缺最新提交）时，
可以在不联网、不重新安装依赖的前提下，把当前源码覆盖进镜像：

```bash
# 1) 先确认镜像存在
docker images | grep flash-agent
# flash-agent-console  flash-agent-runtime  flash-agent-node

# 2) 写一个只做 COPY 的增量 Dockerfile（以已有镜像为基座）
cat > /tmp/Dockerfile.console.patch <<'EOF'
FROM flash-agent-console:latest
USER root
COPY alembic.ini pyproject.toml ./
COPY console ./console
COPY runtime ./runtime
COPY shared ./shared
COPY node ./node
COPY mocks ./mocks
COPY scripts ./scripts
COPY deploy ./deploy
RUN chown -R flashagent:flashagent /app /data /workspace
USER flashagent:flashagent
EOF

# 3) 构建上下文是仓库根目录（不是 deploy/）
docker build -f /tmp/Dockerfile.console.patch -t flash-agent-console:0.1.0 .
```

Runtime 与 Node 同理，只 COPY 各自需要的目录：

```dockerfile
# runtime
FROM flash-agent-runtime:latest
USER root
COPY runtime ./runtime
COPY shared ./shared
RUN chown -R flashagent:flashagent /app /data /workspace
USER flashagent:flashagent

# node
FROM flash-agent-node:latest
USER root
COPY node ./node
COPY shared ./shared
RUN chown -R flashagent:flashagent /app
USER flashagent:flashagent
```

> **为什么必须做这一步**：本机镜像构建于 15 小时前，而 HEAD 之后还有提交。
> 直接跑旧镜像会得到错误的健康判定 —— 历史上旧镜像 `/ready` 里 `table_count=26`；
> 当前判据是 `table_count ≥ 29`（`EXPECTED_TABLES` 是**下限**，不是等值）+ `alembic_head`
> 与代码 head（`0014_backup_metadata`）一致。用增量构建后以 `/ready` 的
> `database.alembic_head` 与 HEAD 对齐作为「镜像与代码同版本」的判据。
>
> 该方案的边界：它**只覆盖源码，不重装依赖**。如果 `requirements.txt` 变了，
> 仍需走方案 1（否则会出现"代码引用了镜像里没装的包"）。可用下面的命令快速判断：

```bash
# 对比镜像内与工作区的 requirements.txt 是否一致
docker run --rm --entrypoint cat flash-agent-console:latest /app/requirements.txt > /tmp/req.image
diff -u /tmp/req.image requirements.txt && echo "依赖未变，可用增量构建"
```

> **v1.1 起 console 镜像还多一层系统依赖**：`deploy/Dockerfile.console` 会从 PGDG
> （默认国内腾讯云镜像 `mirrors.cloud.tencent.com/postgresql/repos/apt`，可用
> `PGDG_MIRROR` / `PGDG_KEY_URL` 覆盖）安装 `postgresql-client-16`
> （`--build-arg PG_MAJOR`，默认 16），在线备份进程内要调用 `pg_dump`/`pg_restore`。
> 增量构建**只覆盖源码、不装系统包**，所以离线环境必须先在能联网的构建机上完整构建一次
> （或把客户端装进基座镜像再 `docker save`/`load` 搬运），否则备份会报「无法执行 pg_dump」：

```bash
# 有网构建机：完整构建（含 PGDG 客户端）
docker build --build-arg PG_MAJOR=16 -f deploy/Dockerfile.console -t flash-agent-console:0.1.0 .
# 目标机验证客户端已就位（版本须 ≥ 服务端）
docker run --rm --entrypoint pg_dump flash-agent-console:0.1.0 --version
```

---

## 6. 目录规划

推荐在测试服务器上固定一套目录，便于备份与排障：

```
/opt/flash-agent/                     # 部署根目录（任意，建议非 /tmp）
├── backend/                          # 后端仓库（compose 上下文 = backend/flash-agent-backend）
│   └── flash-agent-backend/
│       ├── deploy/docker-compose.yml
│       ├── deploy/.env.example
│       └── ...
├── frontend-dist/                    # npm run build 产物（nginx root）
├── nginx/flash-agent.conf            # 反代配置
├── secrets/                          # 主密钥/会话密钥（600，root only，不入口令文件仓库）
│   ├── master.key
│   └── session.secret
├── backups/                          # 异地备份落地（从 /data/backups 定期同步出来）
└── logs/                             # 需要留存时从这里挂载/收集
```

权限与卷：

```bash
sudo install -d -m 0700 /opt/flash-agent/secrets
sudo install -d -m 0755 /opt/flash-agent/{frontend-dist,nginx,backups,logs}
```

Docker 卷由 compose 创建，名字带项目前缀（默认项目名 `flash-agent`）：

| 卷 | 用途 |
|---|---|
| `flash-agent_postgres-data` | PostgreSQL 数据目录（**必须本地盘**，禁止 NFS/SMB） |
| `flash-agent_console-data` | 备份产物（`/data/backups/*.dump`）与运行期临时文件 |
| `flash-agent_runtime-data` | Runtime 状态（凭证、配置、Session） |
| `flash-agent_runtime-workspace` | Runtime 工作区 |

> **别名的坑（实测）**：compose 里 Runtime/Node 用的是**具名卷**，卷目录默认属主是 `root:root`（0755），
> 而容器内进程是 uid 10001。手工 `docker run` 挂新具名卷时，第一次启动会 `Permission denied`。
> 处理办法见 05 章 §3（用同镜像以 root 改一次属主）。

---

## 7. 网络前提

| 项目 | 要求 |
|---|---|
| Console 到设备 | 设备主动连 Console（WSS 长连接，心跳 15s），无反向拨号 |
| Console 到 PostgreSQL | 5432（compose 内网服务名 `postgres`；外部 PG 时只放行 Console 主机 + TLS） |
| Node 到 dockerd | 需开启 Docker API over TLS（2376），见 04 章 |
| Runtime 到模型端点 | 可访问 OpenAI 兼容 API（测试环境用 Mock LLM，见 07 章） |
| DNS | Console/Runtime/Node 需能解析彼此主机名（compose 网络内用服务名） |
| 时间同步 | 必须开 NTP：控制通道信封有 TTL 与时间戳校验，时钟漂移过大会被拒 |

---

## 8. 前置检查脚本（可整段复制）

```bash
#!/bin/sh
set -eu
echo "== OS =="; uname -srm
echo "== Docker =="; docker version --format '{{.Server.Version}} / API {{.Server.APIVersion}}'
echo "== Compose =="; (docker compose version || docker-compose version) 2>/dev/null | head -1
echo "== Disk =="; df -h /var/lib/docker | tail -1
echo "== Images =="; docker images | grep -E "flash-agent|python|pgvector" || echo "（无）"
echo "== Ports in use =="; (ss -lnt 2>/dev/null || netstat -lnt) | grep -E ':(5432|8000|8080|8090|8091|8092|18000|18090|18091)\b' || echo "（占用检查：无冲突）"
echo "== PG client =="; pg_dump --version 2>/dev/null || echo "（宿主无 pg_dump：console 镜像内置 PGDG postgresql-client-16）"
echo "== PG server =="; if docker ps --format '{{.Names}}' | grep -qx 'flash-agent-postgres-1'; then
  docker exec flash-agent-postgres-1 pg_isready -U "${FA_PG_USER:-flashagent}" -d "${FA_PG_DB:-flashagent}"
else
  echo "（compose postgres 未启动：外部 PG 请按 §3 核对版本/vector/TLS）"
fi
```

---

## 代码依据

- 基础镜像与依赖安装：`deploy/Dockerfile.console` / `Dockerfile.runtime` / `Dockerfile.node`
- PG 客户端安装（PGDG `postgresql-client-${PG_MAJOR}`）：`deploy/Dockerfile.console`
- PG 服务与初始化脚本：`deploy/docker-compose.yml`、`deploy/postgres/initdb/01_extensions.sql`
- PG 前置阈值（版本/扩展/TLS）：`console/db/dialect/postgres.py`（`FA_PG_MIN_SERVER_VERSION`、`FA_PG_REQUIRED_EXTENSIONS`、`FA_ALLOW_INSECURE_PG`）
- compose 项目名、端口、卷：`deploy/docker-compose.yml`
- 表数量基线（决定「镜像是否与代码同版本」的判据）：`console/api/routes/health.py`（`EXPECTED_TABLES`）与 `console/migrations/versions/*`
- 运行时状态目录：`runtime/service.py`、`runtime/control_client.py`、`node/service.py`
