# 05 · Runtime 部署

Runtime 是真正跑 Agent 的进程：本地 Session、配置双阶段应用、遥测上报、断连降级。
本套拓扑需要 **3 个 Runtime 实例**。

- 一次性 Enrollment Token 注册 → 之后用设备凭证连 WSS
- `/data`（状态/凭证/配置）与 `/workspace`（工作区）必须持久化
- 非 root 运行（uid 10001）
- **不挂 `docker.sock`、不 privileged**：Runtime 不管理容器

---

## 1. 镜像

| 项 | 值 |
|---|---|
| 镜像 | `flash-agent-runtime:0.1.0`（`deploy/Dockerfile.runtime`） |
| 用户 | uid/gid 10001 |
| 工作目录 | `/app` |
| 目录 | `/data`（状态）、`/workspace`（工作区） |
| 监听 | `uvicorn runtime.service:app --host 0.0.0.0 --port 8080` |
| 健康检查 | `GET /health` |

```bash
cd backend/flash-agent-backend
docker build -f deploy/Dockerfile.runtime -t flash-agent-runtime:0.1.0 .
```

镜像里只含 `runtime/` 与 `shared/`，**不含** console/mocks —— Runtime 无法访问管理面代码与数据库。

---

## 2. 环境变量清单

### 2.1 身份与连接

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_RUNTIME_ID` | **是** | 空 | Runtime 在 Console 的 id（预登记时生成） |
| `FA_RUNTIME_NAME` | 否 | `FA_RUNTIME_ID` | 注册时上报的展示名 |
| `FA_CONSOLE_URL` | **是** | `http://127.0.0.1:8000` | Console 基址（注册用 HTTP，WSS 由此推导） |
| `FA_CONSOLE_WS_URL` | 否 | 空 | 覆盖 WSS 基址；为空则 `http→ws` / `https→wss` |
| `FA_ENROLLMENT_TOKEN` | 首次**是** | 空 | 一次性注册令牌；注册成功后凭证落盘，可移除 |
| `FA_RUNTIME_STATE_DIR` | **是** | `./var/runtime` | 状态目录。**容器部署必须 `/data`**（镜像里的 `FA_RUNTIME_CONFIG_DIR=/data` 代码不读，别被名字误导） |
| `FA_RUNTIME_WORKSPACE` | **是** | `/workspace` | 工作区 |
| `FA_NODE_ID` | 否 | 空 | 注册时绑定到哪个 Node（用于归属/操作路由） |
| `FA_CONTROL_ENABLED` | 否 | 自动 | 显式 `0/false` 关闭控制通道；未设置时"有 token 或已有凭证"就开启 |

### 2.2 控制通道行为

| 变量 | 默认 | 说明 |
|---|---|---|
| `FA_HEARTBEAT_INTERVAL_SECONDS` | `15` | 心跳间隔（需 ≤ Console 的离线阈值/3） |
| `FA_TELEMETRY_INTERVAL_SECONDS` | `5` | 遥测批量上报间隔 |
| `FA_RECONNECT_BASE_SECONDS` | `0.5` | 断线重连初始退避 |
| `FA_RECONNECT_MAX_SECONDS` | `30` | 断线重连最大退避 |
| `FA_CONFIG_HEALTH_WINDOW_SECONDS` | `30` | 应用成功后的健康观察窗口；窗口内无异常才把该版本推进为 `last_good`（0 = 立即确认） |
| `FA_CONFIG_HEALTH_FAILURE_THRESHOLD` | `3` | 连续执行失败达到该次数 → 标记当前版本 unhealthy 并回退本地 `last_good`（0 = 关闭该信号） |
| `FA_DRAIN_TIMEOUT_SECONDS` | `10` | 停机排空在途任务的最长等待 |

### 2.3 管理口与执行

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `FA_RUNTIME_INTERNAL_TOKEN` | **是** | 空 | `/v1/execute`、`/v1/drain` 的口令（请求头 `X-Runtime-Token`）。**未配置时一律 401（fail-closed）** |
| `FA_RUNNER_MODE` | 否 | `flash` | `flash` / `native`（未安装 nanobot 时自动回退并标注） |
| `FA_ALLOW_WRITE_TOOLS` | 否 | `0` | 是否允许真实写工具（测试环境保持 `0`） |
| `FA_MOCK_MCP_URL` / `FA_MCP_URL` | 否 | 空 | MCP **完整 JSON-RPC 端点**（含 `/mcp`；前者优先）。语义与升级注意见 §2.4 |
| `FA_PROVIDER_BASE_URL` / `FA_PROVIDER_MODEL` / `FA_PROVIDER_API_KEY` | 否 | 空 | **仅本地兜底**；正常应由控制面下发配置（§6） |
| `FA_EFFECT_LEDGER_MAX_ENTRIES` | `2000` | 副作用账本内存上限 |
| `FA_CONFIG_MAX_INPUT_TOKENS` | `1048576` | `provider.context_window`（输入窗口）上限；**必须与 Console 同值**（t_f9c88ee8） |
| `FA_CONFIG_MAX_OUTPUT_TOKENS` | `393216` | `provider.max_tokens`（输出上限）上限；**必须与 Console 同值**（t_f9c88ee8） |
| `FA_CONFIG_ENV_FILE` | `.env` | token 上限的 `.env` 路径（相对 cwd）；进程环境变量优先，其次该文件（t_9bd98757） |
| `FA_ALLOW_INSECURE_INTERNAL` | 空 | **仅本地开发**：`1` 时允许无口令访问管理口。生产禁止 |

> **token 上限必须两端一致**：Runtime 在启动期/热应用时用同一份契约 Schema
> （`shared.protocols.config_schema`）复核下发的配置，上限同样读
> `FA_CONFIG_MAX_INPUT_TOKENS` / `FA_CONFIG_MAX_OUTPUT_TOKENS`。只把 Console 调大、
> Runtime 仍用默认值 → Console validate 放行的配置在 Runtime 侧校验失败（fail-closed，
> 配置应用被拒）。
>
> **接线（t_9bd98757）**：compose 拓扑里两个变量由 `deploy/docker-compose.yml` 的
> `x-config-token-env` 共享段同时注入 `console` / `runtime` / `node` 三个服务
> （取值来自 `deploy/.env`，未设置时用上表默认值）。**改 `deploy/.env` 后执行
> `docker compose up -d` 重建容器才生效**（容器环境只在创建时注入，运行中的进程不会重读宿主
> 文件）。bare-metal（宿主机 cwd 有 `.env`、直接跑 `uvicorn`）不需要重启：providers 每次
> 校验都现取「进程环境变量 → `.env` → 默认值」，改完下一请求就按新上限判
> （`shared/protocols/env_source.py`；Console 启动日志会打印 `token_limits input=… output=…`
> 与来源 `env` / `env_file` / `default`）。
>
> 配置里的 `context_window` / `max_tokens` 也接受 `262k` / `384K` / `1M` 写法
> （K=1024、M=1048576），Console 落库前已归一成 int，Runtime 只会看到 int。

### 2.4 MCP 端点语义（`FA_MOCK_MCP_URL` / `FA_MCP_URL` / `fa_mcp_servers.endpoint`）

**一句话：填「完整 JSON-RPC 端点」，即包含 `/mcp`（或网关自定义路径）的最终 POST 地址。**

归一只有一处实现（`runtime/mcp_client.py::mcp_endpoint_url`），Console 的「发现工具」
与 Runtime 的 5 个调用点共用同一口径：

| 配置写法 | 实际 POST | 说明 |
|---|---|---|
| `http://mock-mcp:8091/mcp` | `http://mock-mcp:8091/mcp` | ✅ 推荐（UI 占位符与本文全部示例） |
| `http://mock-mcp:8091/mcp/` | `http://mock-mcp:8091/mcp` | 末尾斜杠被归一 |
| `https://mcp.example.com/v1/mcp` | 原样 | 带自定义路径按原样使用 |
| `http://mock-mcp:8091` | `http://mock-mcp:8091/mcp` | 只给 host（历史简写）：补默认 `/mcp` |
| `http://host/api`（**前缀语义**） | `http://host/api` | ⚠️ **不再**追加 `/mcp` |
| `http://host:8091?token=abc` | `http://host:8091/mcp?token=abc` | 无路径：先剥离 query 再补默认路径 |
| `ftp://host/mcp` | — | 拒绝：`MCP endpoint 必须是 http(s) URL` |

> **升级注意（AUD-006 语义变更）**：旧版本对**任何** endpoint 无条件追加 `/mcp`，因此
> 存在把配置写成「前缀」的部署（例如 `FA_MCP_URL=http://gw:8091/api`，旧版实际请求
> `/api/mcp`）。升级后这类配置会请求 `/api` → **404 → 工具面为空**：通道侧按「无工具
> 场景」降级（不报错），Console 发现返回 502 `MCP_DISCOVERY_FAILED`。两个出口都已带上
> 「有路径即按该路径请求（不再自动追加 `/mcp`）」提示，据此把值改成完整端点即可。
> 升级前请 grep 一遍 `FA_MCP_URL` / `FA_MOCK_MCP_URL` 与 Console 的
> `mcp-servers.endpoint`，不要留下前缀式旧值。
>
> 另外：URL 内嵌 `user:pass@` 在 Console 创建期即被拒绝（`400 INVALID_URL`）；任何
> 502 / 审计 / 日志出口的 URL 都会脱敏（userinfo 抹除、查询串折成 `?…`）。

### 2.5 企微原生审批卡片协议面（v1.3.1 F3 P1）

Runtime 长连接（`wss://openws.work.weixin.qq.com`）除 `aibot_msg_callback` 外，新增消费
`aibot_event_callback` 的 `template_card_event`（真机取证 `docs/f3_u1_probe_report.md`）：

| 方向 | 帧 | 要点 |
|---|---|---|
| 出站 | `aibot_send_msg` + `msgtype=template_card` | `card_type=button_interaction`，`button_list`（同意 key=`approve`/拒绝 key=`reject`），`task_id=approval_id`（一卡一单，同 bot 不可重复） |
| 入站 | `aibot_event_callback` + `eventtype=template_card_event` | `body.event.template_card_event.{card_type,event_key,task_id}`、`body.from.userid`、`body.msgid`（每次点击唯一，平台不去重） |
| 回帧 | `aibot_respond_update_msg` + 事件原 `headers.req_id` | `body.response_type=update_template_card` + **同类型完整卡片**（同 `task_id`）；必须 5 秒内，退化成 text_notice → `40058` |
| 补发 | `aibot_send_msg` + `msgtype=template_card` | 审批执行超过 5 秒预算时，先回「处理中」，决策完成后用新消息补发最终状态卡；**新消息必须是新 `task_id`**（`<原 task_id>#r<n>`，同 bot 不可重复），登记进审批项 `card_tasks` 供事件反查 |

- 事件**先落** `$FA_RUNTIME_STATE_DIR/channels/<name>/wecom_card_events.json`（`msgid` 唯一）
  再决策：企微不 ACK 不重投（真机 §5.3），本地台账是「失败不丢」的唯一保障。
- 身份：`from.userid` 明文依赖「bot 由企业超管创建」；加密 userid → fail-closed 拒绝决策
  （见 07 章 4.5 部署 checklist）。
- 可观测：`GET /api/v1/channels/{id}/status` 返回 `card_attention`（`ok/offline/kicked/disabled`）
  与 `approval_card.{sent,send_failures,decisions,denied,refreshes,pending_events}`；
  长连接断开时 `card_attention=offline`。
- 重连后按审批单状态刷新卡片（已过期/已执行/已拒绝），避免「看着还能点、其实已处理」。

---

## 3. 一次性 Token 注册全流程

### 3.1 Console 侧：预登记 Runtime

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/runtimes \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"rt-1","node_id":"0bdd4f56-79f5-417b-95b6-7602071ff537"}'
```

实测响应：`status=pending`，`id` 即 `FA_RUNTIME_ID`。

### 3.2 Console 侧：签发一次性令牌

```bash
curl -s -b /tmp/fa.cookies -X POST \
  "http://127.0.0.1:18000/api/v1/runtimes/a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f/enrollment" \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

拿到 `enrollment_token`（只显示一次，有效期默认 1h，可传 `ttl_seconds`）。

响应自 v1.1 R6 起还带 `deployment` 段（`command` / `image` / `console_url` / `token_env` /
`notes`）：命令由 Console 按本文件的 `docker run` 模板生成（容器名/卷名取 Runtime id 前 8 位），
令牌已内联，可直接复制到目标主机执行，无需再手工拼。跨主机部署时用
`FA_DEPLOYMENT_CONSOLE_URL` 指定目标主机可达的 Console 地址（默认 `http://console:8000`
走 compose 内网）；镜像/网络名分别由 `FA_DEPLOYMENT_RUNTIME_IMAGE` / `FA_DEPLOYMENT_NETWORK`
覆盖。`notes` 里会写明容器名约束与令牌一次性语义。

镜像引用（P3-4 起）默认 = `flash-agent-runtime:<构建版本 tag>` / `flash-agent-node:<构建版本 tag>`，
tag 由 `FA_BUILD_VERSION`（镜像构建期注入）→ 镜像根 `BUILD_VERSION` → `APP_VERSION` 派生，
**不再有 `latest`**：按版本 tag 发布的宿主上并没有 `latest`，照抄 `:latest` 只会
`pull access denied`。构建三件套镜像时务必注入同一个 tag：

```bash
TAG=$(git rev-parse --short HEAD)
docker build --build-arg FA_BUILD_VERSION="$TAG" -f deploy/Dockerfile.console -t flash-agent-console:"$TAG" .
docker build --build-arg FA_BUILD_VERSION="$TAG" -f deploy/Dockerfile.runtime -t flash-agent-runtime:"$TAG" .
docker build --build-arg FA_BUILD_VERSION="$TAG" -f deploy/Dockerfile.node    -t flash-agent-node:"$TAG" .
```

显式配置成 `:latest` 或无 tag 会在 Console **启动期 fail-closed**（`ConfigValidationError`）。

### 3.3 启动 Runtime 容器

```bash
# 1) 独立数据卷 + 修正属主（uid 10001）
docker volume create fa-rt-1-data
docker run --rm -u root -v fa-rt-1-data:/data --entrypoint sh flash-agent-runtime:0.1.0 \
  -c "chown -R 10001:10001 /data"

# 2) 启动（注意：Label 三个都要有，Node 靠它做归属校验；--name 的值必须等于
#    Node 侧 FA_NODE_RUNTIME_CONTAINER，Node 按精确名 inspect，名字对不上就 404）
docker run -d --name fa-runtime-1 --network flash-agent_default \
  --label com.flashagent.managed=true \
  --label com.flashagent.node_id=0bdd4f56-79f5-417b-95b6-7602071ff537 \
  --label com.flashagent.runtime_id=a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f \
  -e FA_RUNTIME_ID=a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f \
  -e FA_RUNTIME_NAME=rt-1 \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_ENROLLMENT_TOKEN=<上一步的令牌> \
  -e FA_RUNTIME_STATE_DIR=/data \
  -e FA_RUNTIME_WORKSPACE=/workspace \
  -e FA_RUNTIME_INTERNAL_TOKEN=<openssl rand -hex 32> \
  -e FA_PROVIDER_BASE_URL=http://mock-llm:8090/v1 \
  -e FA_PROVIDER_MODEL=mock-small \
  -e FA_MOCK_MCP_URL=http://mock-mcp:8091 \
  -e FA_CONFIG_HEALTH_WINDOW_SECONDS=5 \
  -v fa-rt-1-data:/data \
  -v fa-rt-1-workspace:/workspace \
  flash-agent-runtime:0.1.0
```

> **compose 部署路径与上面的 `docker run` 等价**：`deploy/docker-compose.yml` 的 `runtime` 服务已内置
> 同一组 Label，并让 `FA_RUNTIME_ID` 同时驱动「容器环境变量 + `com.flashagent.runtime_id` Label」：
>
> ```yaml
>     # 固定容器名：必须与 node 侧 FA_NODE_RUNTIME_CONTAINER 逐字一致
>     # （不写这行时 compose v2 会命名成 flash-agent-runtime-1 → inspect 404）
>     container_name: flash-agent-runtime
>     labels:
>       com.flashagent.managed: "true"
>       com.flashagent.node_id: ${FA_NODE_ID:-node-dev-1}
>       com.flashagent.runtime_id: ${FA_RUNTIME_ID:-runtime-dev-1}
> ```
>
> 两条路径的硬约束相同：**Label 的 `runtime_id` 必须等于 Console 注册的 Runtime id**（即 §3.1 预登记
> 响应里的 `id`，也正是 `FA_RUNTIME_ID` 要设的值）；`node_id` Label 必须等于该 Runtime 在 Console
> 绑定的 node_id（本机 `FA_NODE_ID`）。compose 默认值 `runtime-dev-1` / `node-dev-1` 只是占位，
> 真机必须用 `FA_RUNTIME_ID=<Console id>`、`FA_NODE_ID=<Console node id>` 覆盖。Node 侧
> `FA_NODE_RUNTIME_ID` 为可选强校验（HTTP 旁路 `/actions/*`）；compose 已设为同一个
> `${FA_RUNTIME_ID}`，因此旁路同样强校验，且不可能与 Label 不一致。
>
> **容器名同样必须对上**：`docker run` 路径的容器名就是 `--name` 的值（本节示例 `fa-runtime-1`），
> Node 的 `FA_NODE_RUNTIME_CONTAINER` 必须填同一个字符串；compose 路径已用
> `container_name: flash-agent-runtime` 固定（同时也是 Node 代码默认值）。Node 用
> `GET /containers/{name}/json` 精确查找、Docker 无前缀回退，名字不一致不是"拒绝"，而是 inspect
> `404`（动作全部失败）。
>
> 改了 Label 或容器名后**必须重建**（两者都是创建期属性，`restart` 不会更新）：
>
> ```bash
> docker compose --profile full up -d --force-recreate runtime
> # 从旧的默认名 flash-agent-runtime-1 切到固定名时，顺手清掉残留旧容器：
> docker rm -f flash-agent-runtime-1 2>/dev/null || true
> ```

### 3.4 被注册链路做了什么

```
Runtime 启动
  └─(1) POST /api/v1/enroll/runtime  {enrollment_token, runtime_name, node_id, ...}
         Console: 校验令牌（一次性）→ 绑定预登记行 → status=online
                  → 签发 device_credential（明文只返回一次）
                  → ensure_runtime_desired()：确保有可下发的默认配置
  └─(2) credential 写入 /data/credential.json (0600)
  └─(3) WSS 连接 /api/v1/control/connect/runtime
         请求头 X-Device-Credential: <凭证>
         → HELLO / WELCOME（协商心跳与协议版本）
         → 收到 CONFIG_DESIRED → CONFIG_FETCH → 应用 → CONFIG_APPLIED
```

实测（3 个 Runtime 全部自动上线并应用默认配置）：

```json
{"runtimes":[
  {"name":"rt-1","status":"online","applied":"fa061d21-...","desired":"fa061d21-...","last_good":"fa061d21-..."},
  {"name":"rt-2","status":"online","applied":"fa061d21-...","desired":"fa061d21-...","last_good":"fa061d21-..."},
  {"name":"rt-3","status":"online","applied":"fa061d21-...","desired":"fa061d21-...","last_good":"fa061d21-..."}
]}
```

> 令牌是一次性的：重复使用会得到 `409 ENROLLMENT_CONSUMED`。
> 需要重新接入时，在 Console 对该 Runtime 重新签发令牌，或（已注册过）直接用持久化的凭证启动。

---

## 4. `/data` 与 `/workspace` 卷

| 路径 | 内容 | 丢了会怎样 |
|---|---|---|
| `/data/config.json` | 当前 `applied` 配置 + `last_good` + 版本号（0600） | 断连期间无法用 last_good 服务；重启后要重新下发配置 |
| `/data/credential.json` | 设备凭证（0600） | 必须重新签发 Enrollment Token 注册 |
| `/data/sessions/` | 生产会话状态 | 会话上下文丢失 |
| `/data/test_sessions/` | L1–L4 测试会话（与生产隔离） | 仅丢历史测试记录 |
| `/workspace` | Agent 文件/产物 | 业务产物丢失 |

实测目录权限：

```bash
$ docker exec fa-runtime-1 ls -la /data
drwxr-xr-x 4 flashagent flashagent   85 .
-rw------- 1 flashagent flashagent 2308 config.json
-rw------- 1 flashagent flashagent  225 credential.json
drwxr-xr-x 2 flashagent flashagent   32 sessions
drwxr-xr-x 2 flashagent flashagent   39 test_sessions
```

**要点**：`config.json` / `credential.json` 是 0600，只有 uid 10001 可读。
不要用 root 手工改它们（改完属主错位会导致 Runtime 启动失败）。

---

## 5. 非 root 运行

镜像已 `USER flashagent:flashagent`（10001），compose 额外加了
`cap_drop: ALL` + `no-new-privileges: true`。

检查：

```bash
docker exec fa-runtime-1 id
# uid=10001(flashagent) gid=10001(flashagent) groups=10001(flashagent)

docker inspect fa-runtime-1 --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}'
# [ALL] [no-new-privileges:true]

docker inspect fa-runtime-1 --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'
# 只应看到 /data 与 /workspace
```

**禁止**：
- `--privileged`
- 挂载 `/var/run/docker.sock`
- 挂载宿主机根目录

---

### 5.1 本地执行工具 `local_exec` 的安全边界（t_a7e0a397，MAJOR-4 已如实降级）

技能脚本要「真的能跑」就需要本地执行能力，因此 Runtime 内置了 `local_exec` 工具。
它的**唯一隔离层就是 Runtime 容器本身**，不另做 namespace/chroot 沙箱，
`workdir` 限制**不构成文件系统边界**：

| 边界 | 事实 |
|---|---|
| 执行位置 | 命令在 Runtime 容器内执行（`bash -lc`），只能看到容器文件系统与挂载进来的 `/workspace`、`/data` |
| 不触宿主 | 容器未开 `--privileged`、未挂 `docker.sock`、未挂宿主根目录（见 §5）→ 命令无法影响宿主机 |
| 工作目录 | `workdir` 只决定**默认工作目录**（`/workspace` 内相对路径；`. `/省略=工作区根；realpath 包含检查，拒绝绝对路径/`..`/符号链接逃逸）。它**不限制**命令的文件访问：命令仍可用 `cat /data/config.json`、`cat ../../…` 等绝对/相对路径读写容器内任意可读路径 |
| 文件系统可达范围（**风险已知**） | 容器内 `/data` 以读写方式挂载且其中有 `config.json`（含 `provider.api_key` **明文**）、credential、`effects.json` 与会话账本 → **任何获批的命令/脚本都能读到 Provider 密钥，也能写状态目录**。这是当前部署形态的已知限制，不是沙箱保证 |
| 超时 | 默认 20s、上限 120s；超时对**整个进程组** SIGKILL（用 `setsid` 自建进程组的子进程可逃逸，容器即边界） |
| 输出 | 每条流最多 64KB，超出截断并标记 |
| 环境变量 | 只透传 PATH/LANG/TZ 等白名单变量，**不传** Provider 密钥等敏感 `FA_*`；`HOME` 指向 workdir。注意：这只覆盖**环境变量**，磁盘上同一份密钥仍可读（见上） |
| 人工审批 | 风险级 `privileged`：**默认每一次工具调用**都在执行前挂起审批（审批粒度 = call_id；批准第 1 次不会让同一次执行里新发出的第 2 次调用免审）；拒绝则完全不执行。**通道关闭「写审批」也不能让它直通**。管理员显式打开免审批开关时例外（见下行） |
| 免审批开关（v1.3.5） | `tools.local_exec.auto_approve=true` 且未禁用时，调用**跳过审批挂起直接执行**（审计照常落盘并标注 `auto_approved=true`）；默认 `false` = 每次调用仍人工审批。开关**只作用于 local_exec**，`http_request_write` 等其它 privileged 工具不受影响；容器隔离边界不变 |
| 开关 | 生效配置 `tools.local_exec: false`（或对象写法 `{"enabled": false}`）→ 工具不下发、执行端也拒绝（管理员禁用）；旧 boolean 写法 `true/false` 继续兼容 |
| 效果账本 | 属写工具，走非幂等效果账本：同一 `call_id` 不会重复执行 |

**审批人/运维必须知道的结论**：批准一次 `local_exec` 等价于「允许在 Runtime 容器权限内
执行任意命令」。因此：

- 「跑不出容器」成立（无宿主挂载、无 docker.sock、cap_drop ALL）；
- 「改不到 `/data`、读不到 Provider 密钥」**不成立** —— 需要更强隔离时必须由部署侧加固：
  1. 执行侧拆成独立进程/容器，`/workspace` 读写 + `/data` **只读**（或根本不挂 `/data`）；
  2. Provider 密钥改为启动期从只读 secret 注入，落盘 `config.json` 不含明文；
  3. 只读根文件系统 + 独立网络命名空间 + cgroup 限额（`bubblewrap`/`unshare` 或独立容器）。

在上述加固落地前，请把 `local_exec` 当「容器内任意代码执行」看待，并在审批时确认命令内容。

---

## 6. 配置应用与 `last_good`

Runtime 的配置生命周期（双阶段 + 健康观察）：

```
CONFIG_DESIRED (Console 推)
   ↓
CONFIG_FETCH   (Runtime 拉取版本与 manifest)
   ↓
CONFIG_PREPARED(本地校验 schema + 落盘 pending)
   ↓
应用（热重载/需要重启的变更由 Console 分类）
   ↓
CONFIG_APPLIED → applied_version_id 更新
   ↓ 观察窗口 FA_CONFIG_HEALTH_WINDOW_SECONDS
   ↓ 窗口内无异常（且连续失败未达阈值）
last_good_version_id 推进到该版本
```

关键语义：

| 概念 | 含义 | 存放 |
|---|---|---|
| `desired_version_id` | Console 希望它跑的版本 | Console DB |
| `applied_version_id` | Runtime 实际加载成功的版本 | Runtime `config.json` + Console 状态 |
| `last_good_version_id` | **最后一次被证明健康**的版本 | Runtime `config.json` + Console 状态 |

- **`last_good` 独立于 `applied`**：应用了一个坏版本，`applied` 会指向坏版本、但 `last_good` 仍是上一个好版本；
- 连续执行失败达到 `FA_CONFIG_HEALTH_FAILURE_THRESHOLD`（默认 3）→ 标记 unhealthy 并**本地回退到 last_good**；
- **Console 断连时 Runtime 继续用 last_good 提供服务**（AT-011），这是设计的核心容灾行为。

验证：

```bash
# Runtime 侧
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"
# {"status":"ok","component":"runtime","version":"0.1.0",
#  "applied_version_id":"166ae1cf-...","last_good_version_id":"166ae1cf-...","config_loaded":true}

# Console 侧（对账视图）
curl -s -b /tmp/fa.cookies \
  http://127.0.0.1:18000/api/v1/runtimes/a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f/state | python3 -m json.tool
```

`/state` 里的 `reconcile` 字段是权威对账结果：

```json
"reconcile": {
  "desired_version_id": "166ae1cf-...",
  "applied_version_id": "166ae1cf-...",
  "last_good_version_id": "fa061d21-...",
  "effective_config_sha256": "f47eec6c...",
  "reconcile_status": "in_sync",
  "has_drift": false
}
```

`has_drift=true` 或 `reconcile_status!=in_sync` 时，用
`GET /api/v1/runtimes/{id}/config:reconcile` 与 `config:diff` 定位差异。

---

## 7. 多 Runtime 实例区分

3 个实例的差异点（缺一个就会互相顶掉）：

| 项 | 必须唯一 | 说明 |
|---|---|---|
| 容器名 | ✅ | `fa-runtime-1/2/3`；Node 的 `FA_NODE_RUNTIME_CONTAINER` 必须填该实例**实际的**容器名（对应本表第 3 列的字面量）。compose 路径固定为 `flash-agent-runtime`（`container_name`，见 §3.3 的 compose 说明） |
| `FA_RUNTIME_ID` | ✅ | Console 里的 id，重复会导致凭证错绑 |
| `/data` 卷 | ✅ | 共用卷会让凭证/配置互相覆盖 |
| `/workspace` 卷 | ✅ | 除非你确实想共享工作区 |
| `com.flashagent.runtime_id` Label | ✅ | Node 归属校验依据；**必须等于 Console 注册的 runtime id**（= 该实例的 `FA_RUNTIME_ID`），不能自由起名 |
| `FA_RUNTIME_INTERNAL_TOKEN` | 建议 | 可按实例不同（口令泄漏影响面更小） |
| `com.flashagent.node_id` Label | 按拓扑 | 必须等于 Console 里该 Runtime 绑定的 `node_id` |

**一个 Node 管几个 Runtime？** 当前实现里 `FA_NODE_RUNTIME_CONTAINER` 是**单个容器名**，
即一个 Node 进程默认只对一个 Runtime 容器执行动作。测试拓扑 2 Node / 3 Runtime 时：

- 方案 A（本次实测采用）：Node A 管 rt-1、Node B 管 rt-2，rt-3 仅注册上线（由 Console 直接下发配置，
  不需要 Node 动作）；
- 方案 B：每台宿主机跑一个 Node 进程，`FA_NODE_RUNTIME_CONTAINER` 各自指向本机容器；
- 需要"一个 Node 管多个 Runtime 并支持升级/回滚"时，属**能力缺口**（见 §9），不要靠改 `runtime_id` Label 绕过。

实测 3 个 Runtime 同时在线、配置一致：

```json
{"runtime_statuses":[
  {"name":"rt-1","status":"online","applied":"166ae1cf-...","last_good":"166ae1cf-..."},
  {"name":"rt-2","status":"online","applied":"166ae1cf-...","last_good":"166ae1cf-..."},
  {"name":"rt-3","status":"online","applied":"166ae1cf-...","last_good":"166ae1cf-..."}
]}
```

---

## 8. 重启验证（凭证明细，实测）

断连/重启后应满足：**不重新注册也能上线，且配置不丢**。

```bash
# 1) 删容器但保留卷（模拟"重建"）
docker rm -f fa-runtime-1

# 2) 重新启动，注意：不带 FA_ENROLLMENT_TOKEN
docker run -d --name fa-runtime-1 --network flash-agent_default \
  --label com.flashagent.managed=true \
  --label com.flashagent.node_id=0bdd4f56-79f5-417b-95b6-7602071ff537 \
  --label com.flashagent.runtime_id=a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f \
  -e FA_RUNTIME_ID=a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_RUNTIME_STATE_DIR=/data \
  -e FA_RUNTIME_INTERNAL_TOKEN=<原值> \
  -v fa-rt-1-data:/data flash-agent-runtime:0.1.0

# 3) 检查
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"
```

实测输出（未提供 Enrollment Token，仍恢复为同一配置）：

```json
{"status":"ok","component":"runtime","version":"0.1.0",
 "applied_version_id":"166ae1cf-b0f3-4f40-88f7-21751ee52746",
 "last_good_version_id":"166ae1cf-b0f3-4f40-88f7-21751ee52746",
 "config_loaded":true}
```

Console 侧同时恢复 `online`：

```json
{"name":"rt-1","status":"online","applied":"166ae1cf-...","desired":"166ae1cf-...","last_good":"166ae1cf-..."}
```

---

## 9. Runtime 侧能力边界（V1 不交付）

| 能力 | 现状 | 影响 |
|---|---|---|
| MCP `stdio` 传输 | **不交付**（Schema 层直接拒绝 `transport=stdio`/`sse`） | 只能接 http MCP |
| 自动对账 Console 重启前的在途 Operation | **不交付**（需人工 `POST /operations/{id}/reconcile`） | 重启后 `unknown` 状态需要人确认 |
| 单 Node 管理多 Runtime 的镜像升级/回滚 | **不交付**（`FA_NODE_RUNTIME_CONTAINER` 单值） | 多 Runtime 的升级需逐台 Node 或走方案 B |
| 真实外部模型/企微生产接入 | 测试环境只允许 Mock | 见 07 章说明 |

---

## 10. Runtime 验证清单

```bash
# 1) 进程健康
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"

# 2) 控制通道状态
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/v1/control').read().decode())"

# 3) 生效配置摘要
docker exec fa-runtime-1 python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/v1/config').read().decode())"

# 4) 管理口 fail-closed：不带 X-Runtime-Token 必须 401
docker exec fa-runtime-1 python -c "
import urllib.request,urllib.error,json
req=urllib.request.Request('http://127.0.0.1:8080/v1/execute',data=json.dumps({'messages':[{'role':'user','content':'hi'}]}).encode(),method='POST',headers={'Content-Type':'application/json'})
try:
    urllib.request.urlopen(req); print('FAIL')
except urllib.error.HTTPError as e: print('OK status=',e.code)"

# 5) 归属 Label 三件套（缺任一 → Node 拒绝 restart/start/stop；compose 与 docker run 都必须有）
docker inspect fa-runtime-1 --format '{{json .Config.Labels}}'
# 期望含：com.flashagent.managed=true
#         com.flashagent.node_id=<Console 上该 Runtime 绑定的 node_id>
#         com.flashagent.runtime_id=<Console 注册的 runtime id>（= 容器内 FA_RUNTIME_ID）

# 6) Console 侧
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes | python3 -m json.tool
```

> `/v1/config`、`/v1/control`、`/v1/sessions/{key}` 是**只读本地可观测端点，不校验口令**（设计如此）。
> 这也是 8080 绝不能发布到宿主的原因之一。

---

## 代码依据

- 服务与端点：`runtime/service.py`
- 客户端配置与环境变量：`runtime/control_client.py`（`RuntimeClientConfig.from_env`）
- 状态存储（凭证/配置/last_good/健康窗口/失败阈值）：`runtime/config_store.py`
- 控制通道握手与配置双阶段：`runtime/control_client.py`
- 管理口 fail-closed：`shared/protocols/internal_auth.py`
- MCP 传输限制：`console/api/schemas.py`（`McpServerCreate` 的 validator）
- 注册端点：`console/api/routes/enroll.py`（`/enroll/runtime`）、`console/api/routes/fleet.py`（`/runtimes`、`/runtimes/{id}/enrollment`）
- 镜像：`deploy/Dockerfile.runtime`
