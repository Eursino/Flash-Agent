# 04 · Node Supervisor 部署

Node 是"容器操作代理"：Console 通过 WSS 下发动作，Node 在自己的宿主机上执行
`restart / start / stop / recreate / upgrade / rollback`。

- **绝不挂载 `docker.sock`**：Node 通过 Docker API over TLS 操作容器
- 动作走**白名单**，不接受任意 shell / compose / 镜像参数
- 只能操作**自己名下**的 Runtime 容器（Docker Label 归属校验）

本套拓扑要部署 **2 个 Node**。

---

## 1. 镜像与进程

| 项 | 值 |
|---|---|
| 镜像 | `flash-agent-node:0.1.0`（`deploy/Dockerfile.node`） |
| 用户 | uid/gid 10001（非 root） |
| 工作目录 | `/app` |
| 监听 | `uvicorn node.service:app --host 0.0.0.0 --port 8092` |
| 默认入口 | `python -m node.supervisor health`（只做一次探测；服务化必须覆盖 command） |
| 健康检查 | `GET /health` |

构建：

```bash
cd backend/flash-agent-backend
docker build -f deploy/Dockerfile.node -t flash-agent-node:0.1.0 .
```

> compose 里 Node 用 `expose: 8092`，**不发布到宿主机**。这是刻意的：
> 该端口是管理旁路，一旦暴露等于给外部一个容器操作入口。

---

## 2. 环境变量清单

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_NODE_ID` | **是** | 空 | Node 在 Console 里的 id（预登记时生成，注册时必须一致） |
| `FA_NODE_NAME` | 否 | `FA_NODE_ID` | 展示名 |
| `FA_NODE_HOST_LABEL` | 否 | 空 | 宿主机标签（便于区分物理机） |
| `FA_CONSOLE_URL` | **是** | `http://127.0.0.1:8000` | Console 基址（HTTP，用于注册接口） |
| `FA_CONSOLE_WS_URL` | 否 | 空 | 覆盖 WSS 基址；为空时由 `FA_CONSOLE_URL` 推导（http→ws / https→wss） |
| `FA_NODE_ENROLLMENT_TOKEN` | 首次**是** | 空 | 一次性注册令牌；注册成功后凭证落盘，之后可移除 |
| `FA_NODE_STATE_DIR` | **是** | `./var/node` | 凭证持久化目录，**容器部署必须设为 `/data` 并挂持久卷** |
| `FA_HEARTBEAT_INTERVAL_SECONDS` | 否 | `15` | 心跳间隔 |
| `FA_NODE_ACTION_TOKEN` | **是** | 空 | `/actions/*` 的动作口令；**未配置时一律 401（fail-closed）** |
| `FA_NODE_RUNTIME_CONTAINER` | **是** | `flash-agent-runtime` | 本 Node 管理的 Runtime **容器名**。必须与**实际容器名逐字相同**（Node 用 `GET /containers/{name}/json` 精确查找，Docker 名称查找无前缀回退）：compose 路径本仓库已固定为 `flash-agent-runtime`（见 §5.1），`docker run` 路径则是你 `--name` 的值（本指南示例 `fa-runtime-1`，见 §3.3）。名字对不上 → inspect 404 → 容器动作全部失败 |
| `FA_NODE_RUNTIME_HEALTH_URL` | **是** | `http://runtime:8080/health` | 动作后健康探测地址 |
| `FA_NODE_RUNTIME_ID` | 建议 | 空 | 本 Node 期望管理的 Runtime id；设置了会额外校验 Label 里的 `runtime_id` |
| `FA_NODE_DOCKER_API` | 生产**是** | 空 | Docker API 地址；**必须 TLS**（`tcp://host:2376` 会被规范化为 `https://host:2376`） |
| `FA_NODE_VERIFY_LABELS` | 否 | `1` | 归属 Label 校验开关；生产**禁止**关 |
| `FA_NODE_ALLOWED_RUNTIMES` | 否 | 空 | 额外本地白名单（逗号分隔 runtime_id）；为空时仅靠 Label 校验 |
| `FA_CONTROL_ENABLED` | 否 | 自动 | 显式 `0/false` 关闭控制通道；未设置时按"有 token 或无 token 但有凭证文件"自动判定 |
| `FA_ALLOW_INSECURE_INTERNAL` | 否 | 空 | **仅本地开发**：设为 `1` 才允许无口令访问 `/actions/*`。生产禁止 |

`FA_NODE_ACTION_TOKEN` 生成方式：

```bash
openssl rand -hex 32
```

---

## 3. 设备注册流程（一次性 Enrollment Token）

顺序是「Console 预登记 → 签发一次性令牌 → Node 用令牌换凭证 → 之后一直用凭证连 WSS」。

### 3.1 在 Console 预登记 Node

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/nodes \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"node-a","host_label":"test-host-a"}'
```

响应（实测）：

```json
{
  "data": {
    "id": "0bdd4f56-79f5-417b-95b6-7602071ff537",
    "name": "node-a",
    "host_label": "test-host-a",
    "status": "pending",
    "runtime_count": 0,
    "runtime_ids": []
  },
  "request_id": "..."
}
```

这里的 `id` 就是 `FA_NODE_ID`。

### 3.2 签发一次性令牌

```bash
curl -s -b /tmp/fa.cookies -X POST \
  "http://127.0.0.1:18000/api/v1/nodes/0bdd4f56-79f5-417b-95b6-7602071ff537/enrollment?ttl_seconds=3600" \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

响应：

```json
{
  "data": {
    "token_id": "...",
    "enrollment_token": "<一次性令牌，只显示这一次>",
    "expires_at": "2026-11-20T02:29:31Z",
    "device_type": "node",
    "target_id": "0bdd4f56-..."
  }
}
```

- `ttl_seconds` 范围 60–86400，默认 3600；
- 令牌**只存 SHA-256**，明文只在本次响应里出现一次；
- **用后即吊销**，重放返回 `409 ENROLLMENT_CONSUMED`。

### 3.3 Node 启动并注册

```bash
docker run -d --name fa-node-a --network flash-agent_default \
  -e FA_NODE_ID=0bdd4f56-79f5-417b-95b6-7602071ff537 \
  -e FA_NODE_NAME=node-a \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_NODE_ENROLLMENT_TOKEN=<上一步的令牌> \
  -e FA_NODE_STATE_DIR=/data \
  -e FA_NODE_ACTION_TOKEN=<openssl rand -hex 32 的结果> \
  -e FA_NODE_RUNTIME_CONTAINER=fa-runtime-1 \
  -e FA_NODE_RUNTIME_HEALTH_URL=http://runtime:8080/health \
  -v fa-node-a-data:/data \
  flash-agent-node:0.1.0 \
  uvicorn node.service:app --host 0.0.0.0 --port 8092
```

`FA_NODE_RUNTIME_CONTAINER=fa-runtime-1` 必须**等于 05 章 §3.3 里 `docker run --name` 的实际容器名**
（本指南统一用 `fa-runtime-1`）；compose 路径的固定名是 `flash-agent-runtime`（见 §5.1）。
Node 只做精确名查找（Docker 无前缀回退），名字写成 `flash-agent-runtime` 而容器实际叫
`fa-runtime-1` 时会 inspect 404，restart/start/stop 全部失败。

> 首次挂新具名卷时，卷目录属主是 `root:root`，uid 10001 写不进去。先改一次属主：
> ```bash
> docker run --rm -u root -v fa-node-a-data:/data --entrypoint sh flash-agent-node:0.1.0 \
>   -c "chown -R 10001:10001 /data"
> ```

注册成功后：

- Console 里 Node 状态 `pending → online`；
- 容器内 `/data/credential.json`（0600）保存设备凭证；
- 后续重启**不需要** `FA_NODE_ENROLLMENT_TOKEN`。

### 3.4 注册完成后的验证

```bash
docker exec fa-node-a python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8092/health').read().decode())"
```

实测输出：

```json
{"status":"ok","component":"node","node_id":"0bdd4f56-79f5-417b-95b6-7602071ff537","control_connected":true}
```

`control_connected=true` 说明 WSS 已连上 Console；`false` 时 Node 仍然活着，但 Console 下发的动作收不到。

```bash
docker exec fa-node-a python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8092/ready').read().decode())"
```

实测输出：

```json
{"status":"ok",
 "action_whitelist":["health","reconcile","recreate","restart","rollback","start","stop","upgrade"],
 "runtime_container":"fa-runtime-1",
 "control_enabled":true}
```

---

## 4. Docker API 访问配置（`FA_NODE_DOCKER_API` / TLS）

Node 支持的后端只有一种：**Docker Engine HTTP API over TLS**。

### 4.1 地址规范化规则（代码强制）

| 输入 | 结果 |
|---|---|
| `tcp://host:2376` | 规范化为 `https://host:2376` ✅ |
| `https://host:2376` | 直接使用 ✅ |
| `unix:///var/run/docker.sock` | **拒绝**（等价于交出宿主 root） |
| 任何包含 `docker.sock` 的串 | **拒绝** |
| `http://host:2375` | **拒绝**（明文 Docker API 可被中间人接管容器） |
| 裸 `host:2376` | **拒绝**（缺少协议） |
| 空 | 视为未配置：容器动作一律 `503 BACKEND_UNAVAILABLE` |

### 4.2 启用 dockerd 的 TLS

```bash
# 在 Node 宿主机上（示例路径）
sudo mkdir -p /etc/docker/tls && cd /etc/docker/tls
openssl genrsa -out ca-key.pem 4096
openssl req -new -x509 -days 3650 -key ca-key.pem -sha256 -out ca.pem -subj "/CN=fa-docker-ca"
openssl genrsa -out server-key.pem 4096
openssl req -new -key server-key.pem -subj "/CN=$(hostname)" -out server.csr
# 注意 SAN 必须包含 Node 访问时用的主机名/IP
openssl x509 -req -days 3650 -sha256 -in server.csr -CA ca.pem -CAkey ca-key.pem \
  -CAcreateserial -out server-cert.pem -extfile <(printf "subjectAltName=DNS:%s,IP:127.0.0.1" "$(hostname)")

sudo tee /etc/docker/daemon.json >/dev/null <<'EOF'
{
  "hosts": ["unix:///var/run/docker.sock", "tcp://0.0.0.0:2376"],
  "tls": true,
  "tlscacert": "/etc/docker/tls/ca.pem",
  "tlscert": "/etc/docker/tls/server-cert.pem",
  "tlskey": "/etc/docker/tls/server-key.pem",
  "tlsverify": false
}
EOF
sudo systemctl restart docker
```

**关于 `tlsverify`（重要且实测相关）**：当前 `node/backends.py` 用 `httpx.AsyncClient`
直接请求 `https://host:2376`，**没有实现客户端证书加载**（没有 `DOCKER_CERT_PATH` 支持）。
所以：

- 若 `dockerd` 开启 `tlsverify: true`（强制客户端证书），Node **连不上**；
- 测试环境请用 `tlsverify: false`（服务端 TLS 加密、不校验证书），并**配合防火墙只允许 Node 主机访问 2376**；
- 生产要求双向认证时，正确做法是在 Node 旁边放一个本地 TLS 代理（stunnel/socat）负责客户端证书，
  Node 连本地代理（仍是 `https://`）。这是当前实现的边界，**不要**通过改代码回退到 `docker.sock`。

### 4.3 Node 侧配置

```bash
-e FA_NODE_DOCKER_API=tcp://192.168.10.21:2376
```

自测（Node 容器内）：

```bash
docker exec fa-node-a python - <<'PY'
import asyncio, os
from node.backends import resolve_backend
backend = resolve_backend()
print(type(backend).__name__)
print(asyncio.run(backend.inspect(os.environ["FA_NODE_RUNTIME_CONTAINER"]))["Name"])
PY
```

> 未配置 `FA_NODE_DOCKER_API` 时 Node 仍可注册、可心跳、可被 Console 看到，但**任何容器动作都会失败**
> （`503 BACKEND_UNAVAILABLE`）。这是 fail-closed，不是 bug。

---

## 5. 容器标签白名单机制

Node 在执行任何动作前会 `inspect` 目标容器并校验三个 Label：

| Label | 期望值 |
|---|---|
| `com.flashagent.managed` | `true` |
| `com.flashagent.node_id` | 本 Node 的 `FA_NODE_ID` |
| `com.flashagent.runtime_id` | **必须存在，且等于 Console 注册的 Runtime id**（即该容器的 `FA_RUNTIME_ID`）。WSS 路径（Console 下发 `runtime_id`）恒强校验；HTTP 旁路仅在配置了 `FA_NODE_RUNTIME_ID` 时强校验 |

规则：

1. 三个 Label **缺任何一个**即拒绝（fail-closed）；
2. Label 里的 `node_id` 与本机不一致 → 拒绝（"容器属于 Node X，不是本机 Y"）；
3. 配置了 `FA_NODE_RUNTIME_ID`（或动作来自 Console 下发）时，Label 里的 `runtime_id` 与目标不一致 → 拒绝（"容器属于 Runtime A，不是目标 B"）；
4. 后端不支持 `inspect`（无法校验）→ 拒绝执行；
5. 动作本身还必须在白名单内：`restart / start / stop / health / reconcile / recreate / upgrade / rollback`；
6. **禁止参数透传**：`/actions/{action}` 不接受任意镜像名/shell 参数；镜像类动作的目标镜像必须由
   Console 下发且符合"固定 tag 或 sha256 digest"；
7. **目标容器名必须等于实际容器名**：Node 用 `GET /containers/{目标名}/json` 做**精确名**查找
   （Docker 名称查找无前缀回退），所以 `FA_NODE_RUNTIME_CONTAINER` 写错不是"拒绝"，而是 inspect
   `404`（动作直接失败）。compose v2 在服务未声明 `container_name` 时按 `<project>-<service>-1`
   命名，本仓库 `deploy/docker-compose.yml` 已把 runtime 的 `container_name` 固定为
   `flash-agent-runtime`（§5.1）；`docker run` 路径则必须填 `--name` 的实际值。

因此 Runtime 容器创建时**必须**带这三个 Label（05 章 §3 的命令里已包含）：

```bash
--label com.flashagent.managed=true \
--label com.flashagent.node_id=<node_id> \
--label com.flashagent.runtime_id=<runtime_id>
```

### 5.1 compose 部署路径（与上面的 `docker run` 等价）

用 `deploy/docker-compose.yml` 起 Runtime 时**不需要额外手工加 Label**——`runtime` 服务已内置：

```yaml
    # 容器名必须与 node 侧 FA_NODE_RUNTIME_CONTAINER 逐字一致（Node 精确名 inspect）；
    # 不写这一行 compose v2 会按 <project>-<service>-1 命名成 flash-agent-runtime-1
    container_name: flash-agent-runtime
    labels:
      com.flashagent.managed: "true"
      com.flashagent.node_id: ${FA_NODE_ID:-node-dev-1}
      com.flashagent.runtime_id: ${FA_RUNTIME_ID:-runtime-dev-1}
    environment:
      FA_RUNTIME_ID: ${FA_RUNTIME_ID:-runtime-dev-1}
```

两条路径语义完全一致（Label 三件套 + 容器内 `FA_RUNTIME_ID` + 容器名对齐），只是入口不同：

- **容器名**：compose 路径由 `container_name: flash-agent-runtime` 固定，`node` 服务的
  `FA_NODE_RUNTIME_CONTAINER` 也是同一个字面量（也与 Node 代码默认值一致），所以 inspect
  找得到；若你删掉/改写 `container_name`，必须把 `node.environment.FA_NODE_RUNTIME_CONTAINER`
  改成同一个值（compose v2 默认名是 `flash-agent-runtime-1`，v1 是 `flash-agent_runtime_1`），
  否则 `GET /containers/{name}/json` 直接 404，动作全部失败；
- Label 的 `runtime_id` 与容器内 `FA_RUNTIME_ID` 取自**同一个变量**（`${FA_RUNTIME_ID}`），
  所以容器身份与 Label 不可能互相漂移；
- 但该值**必须等于 Console 里注册的 Runtime id**（`POST /api/v1/runtimes` 响应里的 `id`，
  见 05 章 §3.1）——compose 的默认值 `runtime-dev-1` 只是占位：
  `FA_RUNTIME_ID=<Console 注册 id>` 必须显式设置。否则 Console 下发 `restart` 时 Node 会以
  「容器属于 Runtime A，不是目标 B」拒绝（`COMMAND_REJECTED`）；
- `FA_NODE_ID` 同时决定本机 Node 的 `FA_NODE_ID` 与 Label 的 `node_id`，与 `docker run` 里手工
  填 `<node_id>` 等价；
- Node 侧的 `FA_NODE_RUNTIME_ID` 是**可选强校验**：HTTP 旁路 `/actions/*` 配了它才强校验
  `runtime_id`；WSS 路径的 `runtime_id` 始终来自 Console 操作下发并恒强校验。compose 已把它设为
  同一个 `${FA_RUNTIME_ID}`，因此旁路路径也具备 `runtime_id` 强校验。

改完 Label 后的既有容器需要重建才生效：`docker compose --profile full up -d --force-recreate runtime`；
直接 `restart` 不会更新 Label（Compose 的 Label 是创建期属性）。**容器名同理是创建期属性**：从旧的
默认名（`flash-agent-runtime-1`）切到固定名时，`--force-recreate` 会新建名为 `flash-agent-runtime`
的容器，旧容器可能仍以停止态存在，需 `docker rm -f flash-agent-runtime-1`（或先 `docker compose
--profile full down`）清理，避免误操作到旧容器。

`FA_NODE_VERIFY_LABELS=0` 可以关掉校验，但**只允许在单测/临时排障时用**：关掉之后任何能访问
Node 管理口的人都可以操作本机任意容器。

---

## 6. 安全约束（务必逐条遵守）

| 约束 | 原因 |
|---|---|
| **不要把 `docker.sock` 挂给 Node**（也不要挂给 Runtime） | 等同宿主 root；实现的 Docker API 路径已明确拒绝 `unix:` |
| `/actions/*` 必须配置 `FA_NODE_ACTION_TOKEN` | 该口是控制面旁路；口令缺失时实现直接 401 |
| 8092 端口不发布到宿主机 / 不放行防火墙 | 与上一条同源，缩小攻击面 |
| `FA_NODE_VERIFY_LABELS` 保持 `1` | 防止 Node 被诱导操作别人的容器 |
| 2376 只对 Node 主机放行 | Docker API 权限等于宿主 root |
| Node 容器 `cap_drop: ALL` + `no-new-privileges` | compose 已内置 |
| 镜像必须固定 tag/digest | 防止 `latest` 漂移导致回滚不可复现 |

---

## 7. 2 个 Node 的部署差异

两个 Node 只有三处不同：

| 项 | Node A | Node B |
|---|---|---|
| `FA_NODE_ID` | 预登记 node-a 的 id | 预登记 node-b 的 id |
| `FA_NODE_RUNTIME_CONTAINER` / `FA_NODE_RUNTIME_HEALTH_URL` | 指向它管理的 Runtime 容器 | 指向它管理的 Runtime 容器 |
| 数据卷 | `fa-node-a-data` | `fa-node-b-data` |

`FA_NODE_ACTION_TOKEN` 建议**每个 Node 用不同值**（口令泄漏时影响面更小）。

实测两个 Node 同时在线：

```json
{"nodes":[{"name":"node-a","status":"online","runtime_count":2},
          {"name":"node-b","status":"online","runtime_count":1}]}
```

---

## 8. Node 验证清单

```bash
# 1) 进程健康 + 控制通道
docker exec fa-node-a python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8092/health').read().decode())"
# {"status":"ok","component":"node",...,"control_connected":true}

# 2) 动作白名单
docker exec fa-node-a python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8092/actions').read().decode())"

# 3) 口令校验：不带口令必须 401
docker exec fa-node-a python -c "
import urllib.request,urllib.error
req=urllib.request.Request('http://127.0.0.1:8092/actions/health',method='POST')
try:
    urllib.request.urlopen(req)
    print('FAIL: 未带口令竟然放行')
except urllib.error.HTTPError as e:
    print('OK, status=',e.code)"

# 4) 带口令执行一次健康动作
docker exec fa-node-a python -c "
import os,urllib.request
req=urllib.request.Request('http://127.0.0.1:8092/actions/health',method='POST',
    headers={'X-Node-Token':os.environ['FA_NODE_ACTION_TOKEN']})
print(urllib.request.urlopen(req).read().decode())"

# 5) Console 侧状态
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/nodes | python3 -m json.tool
```

> 第 4 步在**未配置** `FA_NODE_DOCKER_API` 时会拿到 `503 BACKEND_UNAVAILABLE`（预期）；
> 配置了 TLS Docker API 后才会返回真实动作结果。

---

## 代码依据

- 服务与端点：`node/service.py`
- 动作白名单与阶段：`node/supervisor.py`（`ALLOWED_ACTIONS`、`PHASE_*`）
- 归属 Label 校验：`node/ownership.py`
- Docker API 与 TLS 规范化：`node/backends.py`（`normalize_docker_api_url`）
- 环境变量：`node/control_client.py`（`NodeClientConfig.from_env`）、`node/supervisor.py`（`SupervisorConfig.from_env`）
- 内部口令 fail-closed：`shared/protocols/internal_auth.py`
- 注册端点：`console/api/routes/fleet.py`（`/nodes`、`/nodes/{id}/enrollment`）、`console/api/routes/enroll.py`（`/enroll/node`）
- 控制通道：`console/api/routes/control.py`（`/control/connect/node`）
