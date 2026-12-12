# 06 · 端到端注册与验证演练（含实测输出）

本章是**可照做**的完整演练：从零到「1 Console + 2 Node + 3 Runtime 全部在线、配置下发成功、L1~L4 通过」。

- 演练环境：本机 Docker 26.1.4 / API 1.45，compose 独立二进制 v2.40.3，镜像按 `01_prerequisites.md` §4.3 重建到 HEAD 代码
- 项目名：`fadoc`（用 `-p` 隔离，不污染已有 `flash-agent` 项目）
- 全部输出均为**真实执行结果**，可以直接和你的环境对照

> **执行位置提醒**：下面的 `curl` 示例都假设你在 **Docker 宿主机** 上执行。
> 本次演练的 shell 在一个容器里，访问不到宿主发布的 `127.0.0.1:18100`，
> 因此实际验证是用 `docker exec fadoc-console-1 python /app/xxx.py`（httpx）在 compose 网络内完成的。
> 两种方式等价，只是入口不同。

---

## 0. 准备环境变量文件

```bash
# /opt/flash-agent/compose.env
FA_ENV=development
FA_LOG_LEVEL=INFO
FA_SESSION_SECRET=<openssl rand -hex 32>
FA_MASTER_KEY=<openssl rand -base64 48>
FA_MASTER_KEY_VERSION=1
FA_BOOTSTRAP_ADMIN_USERNAME=admin
FA_BOOTSTRAP_ADMIN_PASSWORD=<一次性强口令>
FA_RUNTIME_INTERNAL_TOKEN=<openssl rand -hex 32>
FA_NODE_ACTION_TOKEN=<openssl rand -hex 32>
FA_NODE_DOCKER_API=
# Docker API 客户端证书（mTLS）：三项都是容器内路径，必须同时配置；都不配时 /ready 报 degraded
FA_NODE_DOCKER_TLS_DIR=
FA_NODE_DOCKER_TLS_CA=
FA_NODE_DOCKER_TLS_CERT=
FA_NODE_DOCKER_TLS_KEY=
SSL_CERT_FILE=
FA_CONSOLE_PORT=18000
FA_MOCK_LLM_PORT=18090
FA_MOCK_MCP_PORT=18091
```

本次演练实际使用的端口是 18100/18190/18191（为了不和已有环境冲突）；
下文命令按 `18000` 写，你按自己的 `FA_CONSOLE_PORT` 替换即可。

---

## 1. 启动 Console + Mock 服务

```bash
cd backend/flash-agent-backend
docker-compose -p fadoc --env-file /opt/flash-agent/compose.env \
  -f deploy/docker-compose.yml up -d
```

实测输出：

```
 Network fadoc_default  Creating
 Volume fadoc_console-data  Creating
 Container fadoc-mock-llm-1  Creating
 Container fadoc-mock-mcp-1  Creating
 Container fadoc-mock-llm-1  Healthy
 Container fadoc-console-1  Started
```

## 2. 健康与就绪

```bash
curl -s http://127.0.0.1:18000/health
curl -s http://127.0.0.1:18000/ready
```

实测：

```json
{"status":"ok","version":"0.1.0"}
```

```json
{"status":"ok","version":"0.1.0",
 "database":{"journal_mode":"wal","synchronous":2,"foreign_keys":1,"busy_timeout":250,
             "user_version":5,"table_count":28},
 "storage":{"path":"/data/flash_agent_console.db","free_bytes":12916625408,
            "min_free_bytes":52428800,"writable":true,"guard_enabled":true}}
```

判据：`user_version=5`（迁移到头）、`table_count=28`、`storage.writable=true`。

## 3. 登录（拿会话 Cookie + CSRF）

```bash
LOGIN=$(curl -s -c /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/auth/login \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -d '{"username":"admin","password":"<你的口令>"}')
CSRF=$(printf '%s' "$LOGIN" | sed -n 's/.*"csrf_token":"\([^"]*\)".*/\1/p')
echo "$CSRF"
```

实测响应（节选）：

```json
{"data":{"user":{"username":"admin","roles":["system_admin"]},
         "csrf_token":"Y4Ors3-...","expires_at":"2026-11-20T09:28:26.730620Z"},
 "request_id":"..."}
```

之后所有写请求都要带 `-b /tmp/fa.cookies -H "X-CSRF-Token: $CSRF" -H 'Origin: http://localhost:5173'`。

## 4. 预登记 2 个 Node

```bash
NODE_A=$(curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/nodes \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"node-a","host_label":"test-host-a"}' | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')

NODE_B=$(curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/nodes \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"node-b","host_label":"test-host-b"}' | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')

echo "node-a=$NODE_A"; echo "node-b=$NODE_B"
```

实测：

```
node-a=0bdd4f56-79f5-417b-95b6-7602071ff537
node-b=3bf062dd-9fdd-4652-b6b5-cdd503c50030
```

状态初始为 `pending`：

```json
{"id":"0bdd4f56-...","name":"node-a","status":"pending","runtime_count":0}
```

## 5. 创建 3 个 Runtime（2 个挂 node-a，1 个挂 node-b）

```bash
create_runtime() {
  curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/runtimes \
    -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
    -d "{\"name\":\"$1\",\"node_id\":\"$2\"}"
}
RT1=$(create_runtime rt-1 "$NODE_A" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
RT2=$(create_runtime rt-2 "$NODE_B" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
RT3=$(create_runtime rt-3 "$NODE_A" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')
```

实测：

```
rt-1=a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f  (node-a)
rt-2=2d69d2ba-ca35-48cd-89de-6aa9df7e2bde  (node-b)
rt-3=3e2baf08-a49a-4e33-879e-df57f536979b  (node-a)
```

## 6. 签发 5 个一次性令牌

```bash
TOKEN_NODE_A=$(curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/nodes/$NODE_A/enrollment \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  | sed -n 's/.*"enrollment_token":"\([^"]*\)".*/\1/p')

TOKEN_RT1=$(curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/runtimes/$RT1/enrollment \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  | sed -n 's/.*"enrollment_token":"\([^"]*\)".*/\1/p')
# rt-2 / rt-3 / node-b 同理
```

实测响应结构：

```json
{"data":{"token_id":"...","enrollment_token":"JEv0697S...","expires_at":"2026-11-20T02:29:31Z",
         "device_type":"node","target_id":"0bdd4f56-..."}}
```

> 令牌**只显示一次**（库里只存 SHA-256）。用掉了就没了，重放会 `409 ENROLLMENT_CONSUMED`。

## 7. 启动 3 个 Runtime 与 2 个 Node

Runtime（以 rt-1 为例，其余两个只改 id/卷名/Label）：

```bash
docker volume create fa-rt-1-data
docker run --rm -u root -v fa-rt-1-data:/data --entrypoint sh fadoc-runtime:latest \
  -c "chown -R 10001:10001 /data"

docker run -d --name fa-runtime-1 --network fadoc_default \
  --label com.flashagent.managed=true \
  --label com.flashagent.node_id=$NODE_A \
  --label com.flashagent.runtime_id=$RT1 \
  -e FA_RUNTIME_ID=$RT1 -e FA_RUNTIME_NAME=rt-1 \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_ENROLLMENT_TOKEN=$TOKEN_RT1 \
  -e FA_RUNTIME_STATE_DIR=/data -e FA_RUNTIME_WORKSPACE=/workspace \
  -e FA_RUNTIME_INTERNAL_TOKEN=$FA_RUNTIME_INTERNAL_TOKEN \
  -e FA_PROVIDER_BASE_URL=http://mock-llm:8090/v1 -e FA_PROVIDER_MODEL=mock-small \
  -e FA_MOCK_MCP_URL=http://mock-mcp:8091 \
  -e FA_CONFIG_HEALTH_WINDOW_SECONDS=5 \
  -v fa-rt-1-data:/data fadoc-runtime:latest
```

实测启动输出：

```
started fa-runtime-1 (runtime_id=a22e5536-..., node=0bdd4f56-...)
started fa-runtime-2 (runtime_id=2d69d2ba-..., node=3bf062dd-...)
started fa-runtime-3 (runtime_id=3e2baf08-..., node=0bdd4f56-...)
```

Runtime 容器日志（正常）：

```
INFO:     Started server process [1]
INFO:     Application startup complete.
INFO:     Uvicorn running on http://0.0.0.0:8080
```

Node（以 node-a 为例）：

```bash
docker volume create fa-node-a-data
docker run --rm -u root -v fa-node-a-data:/data --entrypoint sh fadoc-node:latest \
  -c "chown -R 10001:10001 /data"

docker run -d --name fa-node-a --network fadoc_default \
  -e FA_NODE_ID=$NODE_A -e FA_NODE_NAME=node-a \
  -e FA_CONSOLE_URL=http://console:8000 \
  -e FA_NODE_ENROLLMENT_TOKEN=$TOKEN_NODE_A \
  -e FA_NODE_STATE_DIR=/data \
  -e FA_NODE_ACTION_TOKEN=$FA_NODE_ACTION_TOKEN \
  -e FA_NODE_RUNTIME_CONTAINER=fa-runtime-1 \
  -e FA_NODE_RUNTIME_HEALTH_URL=http://fa-runtime-1:8080/health \
  -v fa-node-a-data:/data \
  fadoc-node:latest uvicorn node.service:app --host 0.0.0.0 --port 8092
```

## 8. 验证 5 个设备全部在线

```bash
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/nodes
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes
```

实测（节点已从 `pending` 变 `online`，且 Runtime 自动应用了默认配置）：

```json
{
  "nodes": [
    {"name":"node-a","status":"online","last_seen_at":"2026-11-20T01:29:31.915189Z","runtime_count":2},
    {"name":"node-b","status":"online","last_seen_at":"2026-11-20T01:29:32.561107Z","runtime_count":1}
  ],
  "runtimes": [
    {"name":"rt-1","status":"online","applied":"fa061d21-...","desired":"fa061d21-...","last_good":"fa061d21-..."},
    {"name":"rt-2","status":"online","applied":"fa061d21-...","desired":"fa061d21-...","last_good":"fa061d21-..."},
    {"name":"rt-3","status":"online","applied":"fa061d21-...","desired":"fa061d21-...","last_good":"fa061d21-..."}
  ]
}
```

Node 自检：

```json
{"status":"ok","component":"node","node_id":"0bdd4f56-...","control_connected":true}
{"status":"ok","action_whitelist":["health","reconcile","recreate","restart","rollback","start","stop","upgrade"],
 "runtime_container":"fa-runtime-1","control_enabled":true}
```

## 9. 配置 Provider / 模型并发布

首次上线时 Console 已自动创建并发布 `company-default` 模板（v1，状态 `applied`）。
演练改成"temperature 0.2 / timeout 45s"发一个新版本。

```bash
# 9.1 找到模板与当前版本
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/config-templates
curl -s -b /tmp/fa.cookies "http://127.0.0.1:18000/api/v1/config-versions?template_id=<template_id>"

# 9.2 创建草稿版本（body 必须符合 RUNTIME_CONFIG_SCHEMA）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/config-versions \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{
    "template_id":"<template_id>",
    "change_summary":"docs 验证：temperature 0.2 / timeout 45s",
    "body":{
      "schema_version":"1.0",
      "runner":{"engine":"flash","mode":"fast_tool","max_model_calls":2,"max_tool_rounds":1,
                "max_recovery_calls":0,"finalize_on_exhaustion":false,"timeout_seconds":45},
      "provider":{"base_url":"http://mock-llm:8090/v1","model":"mock-small",
                  "temperature":0.2,"max_tokens":1024},
      "tools":{"allowed":[],"denied":[],"max_tools_per_request":16}
    }}'

# 9.3 校验 + 发布
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/config-versions/<version_id>/validate \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/config-versions/<version_id>/publish \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

实测：

```json
{"valid":true,"errors":[]}
```

```json
{"version":{"id":"166ae1cf-...","version_no":2,"status":"published","body_sha256":"f47eec6c..."},
 "affected_runtime_ids":["a22e5536-...","2d69d2ba-...","3e2baf08-..."]}
```

## 10. 下发到 Runtime（`config:apply`，必须带 Idempotency-Key）

```bash
curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/runtimes/$RT1/config:apply \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
  -H "X-CSRF-Token: $CSRF" -H "Idempotency-Key: docs-apply-$(date +%s)" \
  -d '{"config_version_id":"166ae1cf-...","deployment_strategy":"immediate"}'
```

实测（HTTP 202）：

```json
{"accepted":true,"operation_id":"a30cb125-...","runtime_id":"a22e5536-...",
 "desired_version_id":"166ae1cf-...","desired_version_no":2,
 "change_class":"hot_reload","previous_applied_version_id":"fa061d21-...","replayed":false}
```

等待并检查（通常 1~3 秒内完成，取决于心跳/tick）：

```bash
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/runtimes/$RT1/state
```

实测：

```json
{"status":"online","control_connected":true,
 "applied_version_id":"166ae1cf-b0f3-4f40-88f7-21751ee52746",
 "desired_version_id":"166ae1cf-b0f3-4f40-88f7-21751ee52746",
 "last_good_version_id":"fa061d21-4a7e-4963-99e9-146a8d41a38f",
 "reconcile":{"reconcile_status":"in_sync","has_drift":false,
              "effective_config_sha256":"f47eec6c..."}}
```

注意 `last_good` 还停在 v1 —— 这是**正确的**：v2 刚应用成功，还在健康观察窗口
（`FA_CONFIG_HEALTH_WINDOW_SECONDS=5`）内，窗口内无异常才推进。等到 L1~L4 跑完再看，
3 个 Runtime 的 `last_good` 都已推进到 v2：

```json
{"name":"rt-1","applied":"166ae1cf-...","last_good":"166ae1cf-..."}
{"name":"rt-2","applied":"166ae1cf-...","last_good":"166ae1cf-..."}
{"name":"rt-3","applied":"166ae1cf-...","last_good":"166ae1cf-..."}
```

## 11. 跑 L1~L4 测试

```bash
for LEVEL in health provider mcp agent_e2e; do
  curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/runtimes/$RT1/tests \
    -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
    -H "X-CSRF-Token: $CSRF" -H "Idempotency-Key: test-$LEVEL-$(date +%s)" \
    -d "{\"level\":\"$LEVEL\",\"prompt\":\"请回复 pong\",\"timeout_seconds\":60}"
done
# 用返回的 test_id 查结果
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/tests/<test_id>
```

实测结果（4 项全部 `succeeded`）：

```json
{"tests":{
 "health":    {"level_label":"L1 健康检查",     "status":"succeeded","metrics":{"model_calls":0,"tool_rounds":0,"total_ms":0}},
 "provider":  {"level_label":"L2 Provider 连通","status":"succeeded","metrics":{"model_calls":1,"tool_rounds":0,"ttft_ms":15,"total_ms":16}},
 "mcp":       {"level_label":"L3 MCP 工具发现", "status":"succeeded","metrics":{"model_calls":0,"tool_rounds":1}},
 "agent_e2e": {"level_label":"L4 Agent 端到端", "status":"succeeded","metrics":{"model_calls":1,"tool_rounds":0,"ttft_ms":15,"total_ms":16,
                                                                            "prompt_tokens":2,"completion_tokens":6}}
}}
```

各等级的判据（实现定义）：

| 等级 | 值 | 判据 |
|---|---|---|
| L1 健康检查 | `health` | 配置已加载、provider 已配置、控制通道状态正常（0 次模型调用） |
| L2 Provider 连通 | `provider` | 向 OpenAI 兼容端点发一次最小 direct 请求成功（model_calls=1） |
| L3 MCP 工具发现 | `mcp` | MCP `initialize` + `tools/list` 成功（只读，不下发写工具） |
| L4 Agent 端到端 | `agent_e2e` | 真实 flash 内核跑一轮 fast_tool，统计真实 model_calls/tool_rounds |
| L4 发布冒烟 | `release_smoke` | 同 agent_e2e，断言更多（发版前用） |

所有测试都在**独立 `test_session_id`** 中执行（`test:<runtime_id>:<test_run_id>`），不污染生产会话。

## 12. 重启验证

见 `05_runtime.md` §8 的实测步骤。摘要：

| 验证点 | 实测结果 |
|---|---|
| Runtime 删容器后不带令牌重建 | `/health` 返回 `applied_version_id`/`last_good_version_id` 与重建前一致，`config_loaded=true` |
| Console 侧状态 | 恢复为 `online`，`applied/desired/last_good` 均为 v2 |
| Console 自身重建（容器重建） | 设备状态会短暂抖动，约 **59 秒**后全部回到 `online`（见 08 章） |

Console 重建后的实测时间线（每 5 秒采样一次）：

```
01:31:07  console 重建开始
01:31:24  node-a=online node-b=offline rt-1=online rt-2=offline rt-3=online
01:31:30  node-a=offline node-b=offline rt-1=offline rt-2=offline rt-3=online
01:31:41  node-a=online node-b=offline rt-1=online rt-2=online rt-3=online
01:32:06  node-a=online node-b=online rt-1=online rt-2=online rt-3=online   ← 全部恢复
```

**这是预期行为，不是故障**：设备在线表在 Console 的进程内存里，重启后要靠心跳/重连重新填。
判断设备真伪故障请等至少 `FA_CONTROL_OFFLINE_THRESHOLD_SECONDS`（默认 45s）。

---

## 13. 演练结果汇总

| 检查项 | 期望 | 实测 |
|---|---|---|
| Console `/ready` | `status=ok`，`table_count=28` | ✅ |
| 登录 + `/me` | 200，`system_admin` | ✅ |
| Node 在线数 | 2 | ✅ 2 |
| Runtime 在线数 | 3 | ✅ 3 |
| 默认配置自动应用 | 3 个 Runtime 都有 `applied` | ✅ `fa061d21` |
| 配置发布 + 下发 | 202 + `applied=v2` + `in_sync` | ✅ |
| `last_good` 推进 | 观察窗口后前进到 v2 | ✅ |
| L1~L4 | 4/4 `succeeded` | ✅ |
| Runtime 重建（无令牌） | 配置/凭证保留 | ✅ |
| Console 重建 | ≤ 60s 全部回 online | ✅ 59s |
| 在线备份 + 校验 | 201 + `integrity=ok` | ✅（见 08 章） |

---

## 代码依据

- 注册与令牌：`console/api/routes/fleet.py`、`console/api/routes/enroll.py`、`console/services/runtime_service.py`
- 注册后的默认配置：`console/services/config_service.py`（`ensure_runtime_desired`、`ensure_company_default`）
- 配置发布/下发：`console/api/routes/configs.py`、`console/api/routes/config_m2.py`、`console/control/plane.py`（CONFIG_DESIRED 推送）
- 测试等级与判据：`shared/protocols/tests.py`、`runtime/test_executor.py`、`console/api/routes/jobs.py`
- 设备状态展示：`console/api/routes/fleet.py`、`console/api/routes/jobs.py`（`/runtimes/{id}/state`）
