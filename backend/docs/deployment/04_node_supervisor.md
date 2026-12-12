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
| `FA_NODE_DOCKER_TLS_DIR` | compose 时 | `./docker-tls` | **宿主**证书目录，compose 以只读方式挂到容器内 `/etc/docker/tls`（只放 ca/client 证书与 client 私钥，不含 `ca-key.pem`） |
| `FA_NODE_DOCKER_TLS_CA` | mTLS 时**是** | 空 | CA 证书路径；Docker 26 的 `--tls` 也要求客户端证书，见 §4.2 |
| `FA_NODE_DOCKER_TLS_CERT` | mTLS 时**是** | 空 | 客户端证书路径（与 KEY 必须成对） |
| `FA_NODE_DOCKER_TLS_KEY` | mTLS 时**是** | 空 | 客户端私钥路径（容器内 uid 10001 必须可读） |
| `SSL_CERT_FILE` | 可选/推荐 | 空 | 指向挂载的 `ca.pem`，让容器内 Python 默认信任本 CA（Docker API 链路不依赖它） |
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
- **用后即吊销**，重放返回 `409 ENROLLMENT_CONSUMED`；
- 响应自 v1.1 R6 起还带 `deployment` 段（`command` / `image` / `console_url` / `token_env` /
  `notes`）：命令由 Console 按 §3.3 的 `docker run` 模板生成（容器名/卷名取 Node id 前 8 位），
  令牌已内联，可直接复制执行。`FA_DEPLOYMENT_NODE_IMAGE` / `FA_DEPLOYMENT_NETWORK` /
  `FA_DEPLOYMENT_RUNTIME_CONTAINER` / `FA_DEPLOYMENT_CONSOLE_URL` 可覆盖默认值。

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

### 4.2 启用 dockerd 的 TLS + 客户端证书（mTLS）

> **实测（Docker 26.1.4 / Go 1.21）：`dockerd --tls` 即使没有 `--tlsverify`、`daemon.json` 里
> `"tlsverify": false`，也照样要求客户端出示证书。**「只加密服务端、不鉴权客户端」的单向 TLS
> 在这个版本上不存在：不带客户端证书连 2376 会被拒（`curl` 报 `certificate required`，
> Python/httpx 报 `ConnectError`）。所以 Node 侧**必须**配客户端证书三件套
> `FA_NODE_DOCKER_TLS_CA / CERT / KEY`，否则容器动作全部失败。

证书用 **config 文件**方式生成：测试服务器是 OpenSSL 1.0.2k，**没有 `-addext`**
（会报 `unknown option -addext`），必须把扩展写进 `-extfile` / `-config`。

#### 4.2.1 CA

```bash
sudo mkdir -p /etc/docker/tls && cd /etc/docker/tls
cat > ca.cnf <<'EOF'
[req]
distinguished_name=dn
x509_extensions=v3_ca
prompt=no
[dn]
CN=fa-docker-ca
[v3_ca]
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash
EOF
openssl genrsa -out ca-key.pem 4096
openssl req -new -x509 -days 3650 -sha256 -key ca-key.pem -out ca.pem -config ca.cnf
# CA 私钥：谁拿到它就能签任意客户端证书 = 直接获得 Docker root 能力
sudo chmod 600 ca-key.pem   # 实测测试服务器上曾遗留 0644，必须收敛
```

> **CA 私钥保护（实测踩过）**：`openssl genrsa` 的产物默认权限取决于 umask，测试服务器上
> `/etc/docker/tls/ca-key.pem` 实测是 `-rw-r--r-- root root`——同机任意用户可读取，就能伪造
> mTLS 客户端证书。部署时**必须** `chmod 600 ca-key.pem`（更严格的做法：`umask 077` 再生成，
> 或签发完客户端证书后把 CA 私钥离线保存，只在签发时短暂上线）。CA 私钥**不要**放进
> Node 的证书目录，也不要挂进容器。

> `basicConstraints=critical,CA:TRUE` **和** `keyUsage=critical,keyCertSign,cRLSign` 两行都不能省，
> 且必须 `critical`。OpenSSL 3 / Python 3.13 的链校验很严：CA 缺 `keyUsage` 直接报
> `CA cert does not include key usage extension`，缺 `basicConstraints` 报
> `invalid CA certificate`。

#### 4.2.2 服务端证书（SAN + AKI）

```bash
cat > server-ext.cnf <<'EOF'
subjectAltName=DNS:<宿主机名>,IP:<Node 访问用的 IP>,IP:127.0.0.1
authorityKeyIdentifier=keyid:always,issuer
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
EOF
openssl genrsa -out server-key.pem 4096
openssl req -new -key server-key.pem -subj "/CN=<宿主机名>" -out server.csr
openssl x509 -req -days 3650 -sha256 -in server.csr -CA ca.pem -CAkey ca-key.pem \
  -CAcreateserial -out server-cert.pem -extfile server-ext.cnf
```

两个必须项：

- `authorityKeyIdentifier=keyid:always,issuer` —— **Python 3.13 不接受没有 AKI 的服务端证书**
  （`Missing Authority Key Identifier`），用 `openssl x509 -req` 默认**不会**加 AKI，必须显式写；
- `subjectAltName` 必须包含 Node 实际连接用的地址（本部署 `IP:192.168.112.55` + `IP:127.0.0.1`），
  只写 CN 不行：主机名/IP 不匹配时 httpx 报 `certificate verify failed: IP address mismatch`。

#### 4.2.3 客户端证书（Node 用）+ 属主

```bash
cat > client-ext.cnf <<'EOF'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=clientAuth
authorityKeyIdentifier=keyid:always,issuer
EOF
openssl genrsa -out client-key.pem 4096
openssl req -new -key client-key.pem -subj "/CN=fa-node-client" -out client.csr
openssl x509 -req -days 3650 -sha256 -in client.csr -CA ca.pem -CAkey ca-key.pem \
  -CAcreateserial -out client-cert.pem -extfile client-ext.cnf

# Node 容器以 uid 10001 运行：私钥必须对它可读，否则容器内 PermissionError（动作全 503）
sudo chown 10001:10001 client-key.pem client-cert.pem
sudo chmod 600 client-key.pem
```

> `client-key.pem` 生成时是 `root:600`，直接 `-v ...:ro` 挂进 Node 容器读不了 —— 这是实测踩过的坑。
> Node 侧的错误信息会提示检查属主（`TLS 证书读取失败 ... uid 10001`）。

#### 4.2.4 让 dockerd 监听 TLS 端口

用 systemd drop-in（本部署实测路径；不要同时用 `daemon.json` 的 `hosts/tls*`，dockerd 会因
「同时指定 `-H` 与 daemon.json host」启动失败）：

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo tee /etc/systemd/system/docker.service.d/tls-api.conf >/dev/null <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/bin/dockerd -H unix:///var/run/docker.sock -H tcp://<监听 IP>:2376 \
  --tls --tlscacert /etc/docker/tls/ca.pem \
  --tlscert /etc/docker/tls/server-cert.pem --tlskey /etc/docker/tls/server-key.pem \
  --containerd=/run/containerd/containerd.sock
EOF
sudo systemctl daemon-reload && sudo systemctl restart docker
```

> 等价写法是 `daemon.json` 里 `"hosts"` + `"tls": true` + `"tlscacert"/"tlscert"/"tlskey"`，
> 但与上面的 `-H` 写法**二选一**（同时存在 dockerd 会启动失败）。

#### 4.2.4a 防火墙收敛：2376 只对 Node 放行（**必做，且必须自己验收**）

Docker API 权限 ≈ 宿主 root，2376 必须按**源地址**收口。这里给的是可执行规程；
文末记录测试服务器的**实际状态**（比目标宽，尚未收敛），照抄前请先跑验收命令。

**步骤 1：查明现状（先看再改）**

```bash
sudo firewall-cmd --get-active-zones
sudo firewall-cmd --zone=public --list-rich-rules
sudo firewall-cmd --zone=docker --list-all          # 本机容器访问宿主走的 zone
ss -ltnp | grep 2376                                # dockerd 实际监听地址
```

**步骤 2A：Node 在独立主机上（推荐形态）——按 /32 放行，删掉所有宽网段规则**

```bash
NODE_IP=192.168.112.60            # 换成该 Node 主机的真实地址
# 先加精确规则，再删宽规则（顺序不能反：先删会短暂断掉 Node）
sudo firewall-cmd --permanent --add-rich-rule="rule family=ipv4 source address=${NODE_IP}/32 port port=2376 protocol=tcp accept"
sudo firewall-cmd --permanent --remove-rich-rule='rule family=ipv4 source address=192.168.112.0/24 port port=2376 protocol=tcp accept'
sudo firewall-cmd --permanent --remove-rich-rule='rule family=ipv4 source address=172.16.0.0/12 port port=2376 protocol=tcp accept'
sudo firewall-cmd --reload
# 验收 1：只剩精确规则
sudo firewall-cmd --zone=public --list-rich-rules
# 验收 2：从 Node 主机访问必须 200/OK
curl -sS --cacert /etc/docker/tls/ca.pem --cert /etc/docker/tls/client-cert.pem \
  --key /etc/docker/tls/client-key.pem https://<监听 IP>:2376/_ping; echo " exit=$?"
# 验收 3：从非授权主机（例如你的办公机）必须超时/拒绝 —— 这条才是真正的证据
timeout 5 curl -sS https://<监听 IP>:2376/_ping; echo " exit=$?"   # 期望 exit!=0
```

**步骤 2B：Node 跑在同一台宿主的容器里（compose）——还要收 docker zone**

容器 → 宿主 IP 的流量落在 firewalld 的 `docker` zone（接口 `docker0` / `br-*`），
而该 zone 默认 `target: ACCEPT`：**此时 public zone 的 rich rule 完全不参与**，
任何本机容器都能连 2376。要真正收口，把这个 zone 改成 default-drop 再逐条放行：

```bash
# 只放行 compose 默认网段（fa-node 所在网络）访问 2376
sudo firewall-cmd --permanent --zone=docker --set-target=DROP
sudo firewall-cmd --permanent --zone=docker --add-rich-rule='rule family=ipv4 source address=172.16.0.0/12 port port=2376 protocol=tcp accept'
sudo firewall-cmd --reload
sudo firewall-cmd --zone=docker --list-all          # 验收：target: DROP + 上述 rich rule
```

> ⚠️ `--set-target=DROP` 会同时影响容器访问宿主**其它**端口（例如容器 → 宿主:`FA_CONSOLE_PORT`）。
> 若你的部署依赖这类访问，需按需再补 `--add-rich-rule` 逐条放行；容器之间的通信
> （compose 服务名/容器 IP）走 FORWARD 链，不受影响。
> 回滚：`sudo firewall-cmd --permanent --zone=docker --set-target=ACCEPT && sudo firewall-cmd --reload`。
>
> 更彻底的路子是把 Node 容器放到独立网络并只保留必要出站，或让 dockerd 只监听一个
> Node 专用网段的地址（`-H tcp://<node-reachable-ip>:2376`）。

**测试服务器的实际状态（2026-11-24 实测，**未收敛**，如实记录）**

```text
$ firewall-cmd --zone=public --list-rich-rules
rule family="ipv4" source address="192.168.112.0/24" port port="2376" protocol="tcp" accept
rule family="ipv4" source address="172.16.0.0/12"   port port="2376" protocol="tcp" accept
$ firewall-cmd --zone=docker --list-all      # target: ACCEPT（容器→宿主 2376 全放行）
$ ss -ltnp | grep 2376
LISTEN 192.168.112.55:2376  ("dockerd",pid=10628,fd=4)
```

即：**LAN 侧放开到整个 /24 与 172.16/12，容器侧未收口**。本次只做文档与规程（不擅自改
共享测试服务器的防火墙，避免影响其它并行工作），部署到生产时按 2A/2B 收敛，并把
上面的三条验收命令作为上线门禁。


#### 4.2.5 连通性验证（Node 宿主机上）

```bash
# 带客户端证书 → 200/OK
curl -sS --cacert /etc/docker/tls/ca.pem \
  --cert /etc/docker/tls/client-cert.pem --key /etc/docker/tls/client-key.pem \
  https://<监听 IP>:2376/_ping; echo " exit=$?"
# 不带客户端证书 → 必须失败（证明 Docker 26 的 --tls 也要求客户端证书）
curl -sS --cacert /etc/docker/tls/ca.pem https://<监听 IP>:2376/_ping; echo " exit=$?"
```

### 4.3 Node 侧配置（三个环境变量）

| 变量 | 必填 | 说明 |
|---|---|---|
| `FA_NODE_DOCKER_TLS_CA` | mTLS 时**是** | CA 证书路径；代码用 `ssl.create_default_context(cafile=...)` 建上下文并 `httpx verify=<ctx>` |
| `FA_NODE_DOCKER_TLS_CERT` | mTLS 时**是** | 客户端证书路径；与 KEY **必须成对**（只配一个 → 动作 `503`，不会静默降级） |
| `FA_NODE_DOCKER_TLS_KEY` | mTLS 时**是** | 客户端私钥路径；容器内 uid 10001 必须可读 |
| `SSL_CERT_FILE` | 可选/推荐 | 指向挂载进来的 `ca.pem`，让容器内**所有** Python TLS 客户端默认信任本 CA。Docker API 这条链路不依赖它（代码用 `FA_NODE_DOCKER_TLS_CA` 显式建上下文），是给容器内其它 HTTPS 出站调用兜底用的 |

三个变量**都不配**时行为与旧版本一致（httpx 默认校验、不加载客户端证书）——
在 Docker 26 上必然连不上，属于配置缺失，不是代码回退。

**启动与 `/ready` 的降级告警（MINOR-2，代码已实现）**：TLS 材料在进程启动时（异步、不占
事件循环）预检一次，之后每次 `GET /ready` 都报告 `docker_tls`，**不再"静默 healthy"**：

```bash
docker exec fa-node-a python -c "import json,urllib.request;d=json.load(urllib.request.urlopen('http://127.0.0.1:8092/ready'));print(json.dumps({'status':d['status'],'docker_tls':d['docker_tls'],'degraded_reasons':d['degraded_reasons']},ensure_ascii=False,indent=2))"
```

| `docker_tls.state` | 含义 | `/ready` 的 `status` |
|---|---|---|
| `ok` | 三件套可用，SSLContext 已加载（并缓存） | `ok` |
| `missing` | 配了 `FA_NODE_DOCKER_API` 但三件套全空 | **`degraded`**（`docker_tls_missing`） |
| `error` | 材料不可用（缺文件/半套/加密私钥/证书与私钥不匹配），`error` 字段带原因 | **`degraded`**（`docker_tls_error`） |
| `not_configured` | 未配置 Docker API（开发态） | `ok`（不涉及 TLS） |

> HTTP 状态码仍是 200（body 里带 `status`），所以**健康检查必须判 `status` 字段**而不是
> 只看 HTTP 码 —— `deploy/docker-compose.yml` 的 node healthcheck 已经这样写：
> TLS 配错时容器显示 `unhealthy`，而不是"healthy 但动作全 503"。
> 失败不缓存：就地修好挂载/属主后 `/ready` 会自动转 `ok`，无需重启。

**Console 侧可观测（v1.2 OBS N1，代码已实现）**：同一份 `docker_tls` 摘要随**注册
（`POST /api/v1/enroll/node`）/ HELLO / 心跳**上报 Console（`error`/`detail` 里的 URL
先脱敏再出容器），落 `fa_nodes.docker_tls_json`，`GET /api/v1/nodes` 出参直接可读，
不必再 `docker exec` 进 node 容器：

| 字段 | 含义 |
|---|---|
| `docker_tls` | `state/enabled/error/degraded/detail` 五键；`null` = 该 Node 还没上报过（**未知**，不是健康） |
| `docker_tls.state` | `ok` / `not_configured` / `missing` / `error`（与 `/ready` 同口径） |
| `degraded` | 该 Node 的**容器执行后端**降级（`missing`/`error` 服务端复算为 `true`；节点整体状态看 `status`） |
| `error` | TLS 材料错误原因（正常/未上报为 `null`） |

`capabilities` 也不再是硬编码：`docker_api` 只在**确实配置了 Docker API 后端**
（`FA_NODE_DOCKER_API` 存在、后端没有退化成 `UnavailableBackend`）时上报；TLS 是否
就绪**不参与**能力判定 —— 它由 `docker_tls.state/degraded` 表达。两者合起来才是
「容器后端可用」的完整证据（缺陷来源：B2 复验 N1，
`docs/evidence/v12_f1_env/b2_reverify.md` §3）。

```bash
# 运维自检：Console 出参里 node-a 的容器后端状态
curl -s -H "Cookie: …" -H "Origin: …" http://127.0.0.1:8000/api/v1/nodes \
  | python -c "import json,sys;[print(n['name'],n['capabilities'],n['docker_tls'],n['degraded'],n['error']) for n in json.load(sys.stdin)['items']]"
```

**compose 部署路径（MAJOR-1，已打通）**：`deploy/docker-compose.yml` 的 `node` 服务已经
透传三个变量 + `SSL_CERT_FILE`，并把宿主证书目录只读挂到容器内 `/etc/docker/tls`：

```yaml
    environment:
      FA_NODE_DOCKER_API: ${FA_NODE_DOCKER_API:-}
      FA_NODE_DOCKER_TLS_CA: ${FA_NODE_DOCKER_TLS_CA:-}
      FA_NODE_DOCKER_TLS_CERT: ${FA_NODE_DOCKER_TLS_CERT:-}
      FA_NODE_DOCKER_TLS_KEY: ${FA_NODE_DOCKER_TLS_KEY:-}
      SSL_CERT_FILE: ${SSL_CERT_FILE:-}
    volumes:
      - ${FA_NODE_DOCKER_TLS_DIR:-./docker-tls}:/etc/docker/tls:ro   # 只放 ca/client 两件 + key
```

因此 compose 部署只需在 `deploy/.env` 里写（**不要**把证书打进镜像）：

```bash
FA_NODE_DOCKER_API=tcp://192.168.112.55:2376
FA_NODE_DOCKER_TLS_DIR=/etc/flash-agent/docker-tls     # 宿主目录（默认 ./docker-tls）
FA_NODE_DOCKER_TLS_CA=/etc/docker/tls/ca.pem           # 容器内路径（挂载点固定为这个目录）
FA_NODE_DOCKER_TLS_CERT=/etc/docker/tls/client-cert.pem
FA_NODE_DOCKER_TLS_KEY=/etc/docker/tls/client-key.pem
SSL_CERT_FILE=/etc/docker/tls/ca.pem
```

宿主目录里只放 `ca.pem` / `client-cert.pem` / `client-key.pem`（**不要放 `ca-key.pem`**），
`client-key.pem` 属主需为 uid 10001 且 `chmod 600`。仓库内默认目录 `deploy/docker-tls/`
已存在（带 `.gitkeep`）并被 `.gitignore` 忽略证书文件。

**`docker run` 部署路径**：

```bash
docker run -d --name fa-node-a --network flash-agent_default \
  ...（§3.3 的全部原有 env 原样保留）... \
  -e FA_NODE_DOCKER_API=tcp://192.168.112.55:2376 \
  -e FA_NODE_DOCKER_TLS_CA=/etc/docker/tls/ca.pem \
  -e FA_NODE_DOCKER_TLS_CERT=/etc/docker/tls/client-cert.pem \
  -e FA_NODE_DOCKER_TLS_KEY=/etc/docker/tls/client-key.pem \
  -e SSL_CERT_FILE=/etc/docker/tls/ca.pem \
  -v /etc/docker/tls/ca.pem:/etc/docker/tls/ca.pem:ro \
  -v /etc/docker/tls/client-cert.pem:/etc/docker/tls/client-cert.pem:ro \
  -v /etc/docker/tls/client-key.pem:/etc/docker/tls/client-key.pem:ro \
  -v /servers/flash-agent/data/node-a:/data \
  --restart unless-stopped \
  flash-agent-node:0.1.0 \
  uvicorn node.service:app --host 0.0.0.0 --port 8092
```

> 末尾那行**启动命令必须写**：镜像默认 `CMD` 是 `python -m node.supervisor health`（一次性探测），
> 不覆盖的话容器起来跑一次健康检查就退出，`--restart unless-stopped` 会让它反复重启。

#### 4.3.1 TLS 版本：不封顶（TLS1.2/TLS1.3 均可）

代码**不再**把 `maximum_version` 封顶到 TLSv1_2，客户端与 dockerd 自行协商到 TLS1.3。

> **事实纠正（2026-11-24 真机复测，推翻旧结论）**：早前写的"TLS1.3 客户端证书协商不兼容、
> 握手必失败、必须封顶 1.2"是**错的**。真实原因是当时握手**完全没带客户端证书**，服务端回
> `TLSV13_ALERT_CERTIFICATE_REQUIRED`（这个 alert 恰恰是 TLS1.3 的证书请求路径），与协议版本无关。
>
> 复测对象：测试服务器 Docker **26.1.4**，同一套客户端证书，分别从宿主（Python 3.13 / OpenSSL 3）
> 与 `fa-node-a` 容器内（Python 3.13.18 / OpenSSL **3.5.7**）各跑一遍：
>
> | 客户端版本策略 | 协商结果 | `/_ping` |
> |---|---|---|
> | 不封顶（1.2–1.3，**当前实现**） | **TLSv1.3** `TLS_AES_128_GCM_SHA256` | 200 OK |
> | 封顶 1.2（旧实现） | TLSv1.2 `ECDHE-RSA-AES128-GCM-SHA256` | 200 OK |
> | 强制 1.3 | TLSv1.3 | 200 OK |
> | 只带 CA、不带客户端证书 | 握手失败 `certificate_required` | — |
>
> 产品代码原样（`DockerApiBackend(...).inspect("fa-runtime-1")`）在不封顶的情况下返回
> `Name=/fa-runtime-1 Status=running`。保留 TLS1.2 的最低版本（不强制 1.3），旧服务端仍可协商。
> 若你的环境确实只支持 TLS1.2，为兼容更老的 dockerd，可在网络层用 `openssl s_client -tls1_2`
> 自测，但**不要**再把"1.3 必失败"当事实引用。

#### 4.3.2 自测（Node 容器内）

```bash
docker exec fa-node-a python - <<'PY'
import asyncio, os
from node.backends import resolve_backend
backend = resolve_backend()
print(type(backend).__name__, "tls:", backend.tls)
print(asyncio.run(backend.inspect(os.environ["FA_NODE_RUNTIME_CONTAINER"]))["Name"])
PY
```

预期：`DockerApiBackend tls: DockerTlsConfig(ca='...', cert='...', key='...')` + 容器名。

> 未配置 `FA_NODE_DOCKER_API` 时 Node 仍可注册、可心跳、可被 Console 看到，但**任何容器动作都会失败**
> （`503 BACKEND_UNAVAILABLE`）。这是 fail-closed，不是 bug。配置了 TLS 但证书读不到/不成对时同样
> 返回 `503`，错误信息里带具体原因（含属主提示），不会退化成无证书连接。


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
| 2376 **按源地址**收口（只放行 Node 主机 / Node 容器网段），并按 §4.2.4a 验收 | Docker API 权限等于宿主 root；**"只对 Node 放行"是一句目标，不是默认状态** —— 现状与验收命令见 §4.2.4a |
| mTLS 三件套必须配齐且 `client-key.pem` 仅 uid 10001 可读 | Docker 26 的 `--tls` 要求客户端证书；私钥泄漏 = 拿到 Docker root |
| `ca-key.pem` 必须 `chmod 600`（且不挂进容器、最好离线保存） | 持 CA 私钥可签任意客户端证书 |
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

# 6) mTLS 就绪状态：必须是 docker_tls.state=ok / status=ok
#    （missing/error 时动作会 503，容器也会 unhealthy —— 见 §4.3）
docker exec fa-node-a python -c "import json,urllib.request;d=json.load(urllib.request.urlopen('http://127.0.0.1:8092/ready'));print(d['status'], d['docker_tls'])"

# 7) 容器内私钥可读性（uid 10001）
docker exec fa-node-a sh -c 'test -r /etc/docker/tls/client-key.pem && echo KEY_READ_OK'
```

> 第 4 步在**未配置** `FA_NODE_DOCKER_API` 时会拿到 `503 BACKEND_UNAVAILABLE`（预期）；
> 配置了 TLS Docker API 后才会返回真实动作结果。

---

## 代码依据

- 服务与端点：`node/service.py`
- 动作白名单与阶段：`node/supervisor.py`（`ALLOWED_ACTIONS`、`PHASE_*`）
- 归属 Label 校验：`node/ownership.py`
- Docker API 与 TLS 规范化：`node/backends.py`（`normalize_docker_api_url`、`DockerTlsConfig` 客户端证书）
- 环境变量：`node/control_client.py`（`NodeClientConfig.from_env`）、`node/supervisor.py`（`SupervisorConfig.from_env`）
- 内部口令 fail-closed：`shared/protocols/internal_auth.py`
- 注册端点：`console/api/routes/fleet.py`（`/nodes`、`/nodes/{id}/enrollment`）、`console/api/routes/enroll.py`（`/enroll/node`）
- 控制通道：`console/api/routes/control.py`（`/control/connect/node`）
