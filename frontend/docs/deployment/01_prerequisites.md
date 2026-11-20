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

## 3. Docker Compose（宿主无 compose 插件时的实测做法）

**本机没有 compose 插件**：

```bash
$ docker compose version
docker: 'compose' is not a docker command.
$ docker-compose version
docker-compose: command not found
```

### 3.1 做法 A（推荐，本套文档验证所用）：独立二进制 v2.40.3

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

### 3.2 做法 B：安装 compose 插件（需要能访问 Docker Hub / 系统源）

```bash
sudo mkdir -p /usr/local/lib/docker/cli-plugins
sudo curl -SL https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-x86_64 \
  -o /usr/local/lib/docker/cli-plugins/docker-compose
sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
docker compose version
```

---

## 4. 镜像获取：Docker Hub 不可达时的实测约束

### 4.1 实测现象

本环境 **Docker Hub 不可达**，`docker pull` 会挂住而不是立刻报错：

```bash
$ timeout 60 docker pull alpine:3.20
3.20: Pulling from library/alpine
25f1d6b1951a: Pulling fs layer
# ... 60s 后超时退出（EXIT=124），没有任何 layer 下载完成
```

PyPI 与 npm 可达（`pip install`、`npm ping` 正常），**只有镜像仓库不可达**。
这意味着：`deploy/Dockerfile.*` 里的 `FROM python:3.13-slim` 在本环境**无法直接构建**。

### 4.2 方案 1（推荐用于正式测试服务器）：内部 registry / 镜像中转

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

### 4.3 方案 2（本次文档验证实际使用）：以已有镜像为基座做增量构建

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
> 直接跑旧镜像会得到错误的健康判定 —— 实测旧镜像 `/ready` 里 `table_count=26`，
> 而当前代码迁移链跑完是 **28** 张表。用增量构建后实测 `table_count=28`，与 HEAD 一致。
>
> 该方案的边界：它**只覆盖源码，不重装依赖**。如果 `requirements.txt` 变了，
> 仍需走方案 1（否则会出现"代码引用了镜像里没装的包"）。可用下面的命令快速判断：

```bash
# 对比镜像内与工作区的 requirements.txt 是否一致
docker run --rm --entrypoint cat flash-agent-console:latest /app/requirements.txt > /tmp/req.image
diff -u /tmp/req.image requirements.txt && echo "依赖未变，可用增量构建"
```

---

## 5. 目录规划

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
| `flash-agent_console-data` | Console SQLite + 备份目录 |
| `flash-agent_runtime-data` | Runtime 状态（凭证、配置、Session） |
| `flash-agent_runtime-workspace` | Runtime 工作区 |

> **别名的坑（实测）**：compose 里 Runtime/Node 用的是**具名卷**，卷目录默认属主是 `root:root`（0755），
> 而容器内进程是 uid 10001。手工 `docker run` 挂新具名卷时，第一次启动会 `Permission denied`。
> 处理办法见 05 章 §3（用同镜像以 root 改一次属主）。

---

## 6. 网络前提

| 项目 | 要求 |
|---|---|
| Console 到设备 | 设备主动连 Console（WSS 长连接，心跳 15s），无反向拨号 |
| Node 到 dockerd | 需开启 Docker API over TLS（2376），见 04 章 |
| Runtime 到模型端点 | 可访问 OpenAI 兼容 API（测试环境用 Mock LLM，见 07 章） |
| DNS | Console/Runtime/Node 需能解析彼此主机名（compose 网络内用服务名） |
| 时间同步 | 必须开 NTP：控制通道信封有 TTL 与时间戳校验，时钟漂移过大会被拒 |

---

## 7. 前置检查脚本（可整段复制）

```bash
#!/bin/sh
set -eu
echo "== OS =="; uname -srm
echo "== Docker =="; docker version --format '{{.Server.Version}} / API {{.Server.APIVersion}}'
echo "== Compose =="; (docker compose version || docker-compose version) 2>/dev/null | head -1
echo "== Disk =="; df -h /var/lib/docker | tail -1
echo "== Images =="; docker images | grep -E "flash-agent|python" || echo "（无）"
echo "== Ports in use =="; (ss -lnt 2>/dev/null || netstat -lnt) | grep -E ':(8000|8080|8090|8091|8092|18000|18090|18091)\b' || echo "（占用检查：无冲突）"
```

---

## 代码依据

- 基础镜像与依赖安装：`deploy/Dockerfile.console` / `Dockerfile.runtime` / `Dockerfile.node`
- compose 项目名、端口、卷：`deploy/docker-compose.yml`
- 表数量基线（决定「镜像是否与代码同版本」的判据）：`console/api/routes/health.py`（`EXPECTED_TABLES`）与 `console/migrations/versions/*`
- 运行时状态目录：`runtime/service.py`、`runtime/control_client.py`、`node/service.py`
