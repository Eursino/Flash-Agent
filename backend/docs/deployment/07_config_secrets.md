# 07 · 配置、密钥与资源清单

本章覆盖四件事：**模型 Provider**、**MCP Server**、**企微 Channel**、**密钥（SecretRef）注入**，
最后给一份 `.env.example` 节选（完整项见 `deploy/.env.example`）。

> 测试环境原则：**只允许 Mock LLM / Mock MCP**，不要接真实外部模型与真实企微。
> 真实接入所需的能力缺口在本章 §6 明确标注。

---

## 1. 配置分层与下发模型

配置分三层继承（scope 由窄到宽）：

| scope | 谁创建 | 作用范围 |
|---|---|---|
| `runtime` | 针对单个 Runtime | 只影响该 Runtime（优先级最高） |
| `runtime_group` | 针对分组 | 影响组内 Runtime |
| `global` | 公司默认（首次使用自动创建 `company-default`） | 全部 Runtime（优先级最低） |

一条配置的生命周期：

```
config-template（模板，绑定 scope）
   └─ config-version（草稿 draft）
        ├─ validate（JSON Schema 校验）
        ├─ publish（发布 published）
        └─ config:apply（下发到某个 Runtime，202 + Operation）
             └─ WSS CONFIG_DESIRED → Runtime 拉取 → 应用 → APPLIED
```

配置体 Schema（`shared/protocols/config_schema.py`，`additionalProperties: false`）：

```json
{
  "schema_version": "1.0",
  "runner": {
    "engine": "flash",                 // flash | native
    "mode": "fast_tool",               // direct | fast_tool | complex
    "max_model_calls": 2,              // 1..64
    "max_tool_rounds": 1,              // 0..16
    "max_recovery_calls": 0,           // 0..8（恢复预算，独立于主预算）
    "finalize_on_exhaustion": false,
    "timeout_seconds": 30              // 1..600
  },
  "provider": {
    "base_url": "http://mock-llm:8090/v1",
    "model": "mock-small",
    "temperature": 0.2,                // 0..2
    "max_tokens": 1024,                // 1..上限（默认 393216=384K，env FA_CONFIG_MAX_OUTPUT_TOKENS 可调）；可写 262k / 384K / 1M
    "vendor": "openai_compatible",     // llama_cpp | vllm | strata | deepseek | openai_compatible | generic
    "context_window": 32768,           // 1024..上限（默认 1048576=1M，env FA_CONFIG_MAX_INPUT_TOKENS 可调）；可写 262k / 1M
    "stream": true,
    "enable_thinking": false,          // 不支持时 UI 必须显示"不支持"
    "reasoning_effort": "none",        // none | low | medium | high
    "extra_params": {},
    "api_key_ref": "my-provider-key"   // 见 §5：Runtime 按引用解析（Console secrets → CONFIG_FETCH 注入）
  },
  "tools": {
    "allowed": [],
    "denied": [],
    "max_tools_per_request": 16
  }
}
```

**明文密钥不能写进配置体**（实测）：

```json
{"valid": false,
 "errors": ["provider: Additional properties are not allowed ('api_key' was unexpected)"]}
```

---

## 2. 模型 Provider 配置

### 2.1 方式 A：直接改配置版本（最简单，测试环境够用）

按 `06` 章 §9 的流程：改 `provider.base_url` / `provider.model` → validate → publish → `config:apply`。

测试环境指向 Mock LLM（compose 内网地址）：

```json
"provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"}
```

### 2.2 方式 B：Provider 预设（供 UI 复用，带能力矩阵）

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/provider-presets \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{
    "name":"mock-small-preset",
    "base_url":"http://mock-llm:8090/v1",
    "model_id":"mock-small",
    "provider_kind":"openai_compatible",
    "options":{"temperature":0.2,"max_tokens":1024,
               "context_window_tokens":32768,"timeout_ms":120000},
    "secret_ref_id":"<secret_id>"
  }'
```

> **无密钥 Provider（本地模型，CR-001）**：`secret_ref_id` 可以省略或传 `null`，
> 上游不需要 `Authorization` 时也能正常保存与调用；密钥本身**没有最小长度限制**
> （1 个字符也合法），但仍拒绝空字符串（空值请改用"不绑定密钥"）。

`options` 的 **PV-003 标准配置项是一等字段**（BUG-001 修复后的规范名）：

| 字段 | 范围 | 默认 |
|---|---|---|
| `context_window_tokens` | 2048~上限（默认 1048576 = 1M，env `FA_CONFIG_MAX_INPUT_TOKENS` 可调） | 32768 |
| `timeout_ms` | 1000~600000（毫秒） | 120000 |
| `max_tokens` | 1~上限（默认 393216 = 384K，env `FA_CONFIG_MAX_OUTPUT_TOKENS` 可调） | 1024 |
| `temperature` | 0~2 | 0.2 |
| `stream` / `enable_thinking` | bool | `true` / 未设置 |
| `reasoning_effort` | none/low/medium/high | 未设置 |
| `vendor` | llama_cpp/vllm/strata/deepseek/openai_compatible/generic | 按 base_url 推断（`api.deepseek.com` 或模型名含 `deepseek-` → `deepseek`） |
| `extra_params` | PV-004 白名单 | `{}` |

**思考开关冲突（DeepSeek 等共用字段的 vendor）**：`enable_thinking=false` 与
`reasoning_effort=high` 在 DeepSeek 上是**同一字段**（关闭思考 = `reasoning_effort=none`）。
两者同时配置且取值矛盾时，Console/Runtime 按 `enable_thinking=false` 生效（显式关思考
优先），并在适配报告 `conflicts[]`（诊断日志 `adapter.conflicts`）里如实列出被忽略的
`reasoning_effort` —— 不会出现「回执说已关闭、实际思考仍开」的假生效。

历史字段名 `context_window` / `timeout_seconds` 仍可作为**入参**被接受并归一
（秒→毫秒），但响应里只出现规范名；两者取值冲突会 400 拒绝。

#### K/M 单位输入（t_f9c88ee8，人类批准）

`context_window_tokens` / `max_tokens`（生效配置里是 `context_window` / `max_tokens`）
接受**整数或带 K/M 单位的字符串**（不分大小写），减少「多写/少写一个 0」的输入错误：

| 写法 | 解析结果 | 说明 |
|---|---|---|
| `1048576` / `"1048576"` | 1048576 | 整数（或纯数字字符串） |
| `"1M"` / `"1m"` | 1048576 | **M = 1024 × 1024**（二进制，非 1000 进制） |
| `"262k"` | 268288 | **K = 1024** |
| `"384K"` | 393216 | 等于默认输出上限 384K |
| `"1.5M"` | 1572864 | 小数可以，换算结果必须仍是整数 |

- **存储恒为 int**：Console 在创建模板/版本、编辑草稿、发布时把单位字符串归一成 int 后
  才落库（`body` 与 `body_sha256` 都按归一后的值算），读回/下发给 Runtime 的永远是 int。
- **非法取值**（`"1G"` / `"abc"` / `"-1k"` / 空串 / `true`）→ 校验失败，文案
  `provider/max_tokens: '1G' 不是合法的 token 数：请写整数或带 K/M 单位的字符串…`；
  Provider Preset 接口对应 `400 INVALID_PROVIDER_OPTION`。
- **上限跟着 env 走**（两种部署形态都有明确时效，t_9bd98757）：

| env | 作用 | 默认 |
|---|---|---|
| `FA_CONFIG_MAX_INPUT_TOKENS` | `provider.context_window`（输入窗口）上限 | `1048576`（1M） |
| `FA_CONFIG_MAX_OUTPUT_TOKENS` | `provider.max_tokens`（输出上限）上限 | `393216`（384K） |
| `FA_CONFIG_ENV_FILE` | 读上限用的 `.env` 路径（默认 `./.env`） | `.env` |

  例：`FA_CONFIG_MAX_OUTPUT_TOKENS=524288` 时 `500K` 接受、`1M` 被拒（validate 与
  Provider Preset API 同一条判定）。

  读取顺序是「进程环境变量 → `FA_CONFIG_ENV_FILE` 指向的 `.env` → 默认值」，**每次校验都
  现取**（`shared/protocols/env_source.py`）。因此：

  - **bare-metal / 直接跑 uvicorn**（宿主机 cwd 有 `.env`）：改完 `.env` **下一请求即生效**，
    不需要重启；
  - **compose 拓扑**：`.env` 只在容器创建时以插值方式注入环境变量（
    `deploy/docker-compose.yml` 的 `x-config-token-env`），改完需 `docker compose up -d`
    重建容器；运行中的容器不会重读宿主文件；
  - 容器内显式注入的环境变量**永远优先**于镜像里的 `.env` 文件（不会被文件覆盖）。

  env 写成非 ASCII 十进制整数（`abc` / `0` / `384K` / `²`）→ 打 WARNING 并**回落默认值**
  （上限只会收紧、不会被放大）；低于该字段固定下限（输入 2048 / 输出 1）→ WARNING 并按
  下限钳制，区间不会倒置。

实测响应（`options` 会被规范化并补全能力矩阵）：

```json
{"id":"5fae9140-...","name":"mock-small-preset",
 "vendor":"openai_compatible",
 "options":{"vendor":"openai_compatible","context_window_tokens":32768,"timeout_ms":120000,
            "max_tokens":1024,"temperature":0.2,"stream":true,"extra_params":{},
            "capabilities":{"vendor":"openai_compatible","label":"OpenAI 兼容通用端点",
                            "streaming":"verified","tool_calls":"verified",
                            "thinking_disable":"unsupported","reasoning_effort":"unverified"}},
 "secret_ref_id":"c0c544ec-...","secret_configured":true}
```

`capabilities` 的含义是**"不支持就明说不支持"**（需求 FR-009）：UI 不应把
`thinking_disable=unsupported` 渲染成可开关项。

### 2.3 模型发现（CR-003 / PV-005）

填好 Base URL + 密钥（或留空）后，可让 Console 代理上游 `GET {base_url}/models`
加载模型列表（权限：`providers:write` 或 `configs:write`，即 config_editor 及以上）：

```bash
# 未保存场景：base_url + 无密钥（本地模型）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/provider-presets/discover-models \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"base_url":"http://mock-llm:8090/v1","timeout_ms":5000}'

# 已保存场景：直接引用 preset（复用其 base_url 与 secret_ref）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/provider-presets/discover-models \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"preset_id":"<preset_id>"}'
```

实测响应：

```json
{"base_url":"http://mock-llm:8090/v1","preset_id":null,"auth_mode":"none",
 "models":[{"id":"mock-small","owned_by":"mock","created":1700000000}],
 "count":1,"upstream_status":200}
```

约定与错误分类（前端按错误码提示，不要只显示"连接失败"）：

| 情形 | HTTP | 错误码 |
|---|---|---|
| 上游不可达 / DNS / 连接被拒 | 502 | `PROVIDER_DISCOVERY_NETWORK_ERROR` |
| 上游超时（`timeout_ms` 可覆盖，默认 `FA_PROVIDER_DISCOVERY_TIMEOUT_MS`=5000） | 504 | `PROVIDER_DISCOVERY_TIMEOUT` |
| 上游 401/403（密钥错误或缺失） | 400 | `PROVIDER_DISCOVERY_UNAUTHORIZED` |
| 上游 404（Base URL 版本段不对）或非 JSON / 缺 `data` | 502 | `PROVIDER_DISCOVERY_INCOMPATIBLE` |
| 上游其它 4xx/5xx | 502 | `PROVIDER_DISCOVERY_UPSTREAM_ERROR` |
| `base_url` 与 `preset_id` 同时给 / 都不给 | 400 | `DISCOVERY_TARGET_CONFLICT` / `DISCOVERY_TARGET_REQUIRED` |
| `api_key` 与 `secret_ref_id` 同时给 | 400 | `DISCOVERY_CREDENTIAL_CONFLICT` |

安全边界：inline `api_key` 只用于当次上游请求（不落库、不写日志、不回显），
审计只记 `base_url` / `auth_mode` / `model_count` / 错误码；Base URL 拒绝内嵌
`user:pass@`、不跟随上游重定向、响应体 1 MB 上限、模型条目上限 500。

### 2.4 切换真实模型（生产，需要出网）

```json
"provider": {
  "base_url": "https://api.example-llm.com/v1",
  "model": "your-model-id",
  "temperature": 0.3,
  "max_tokens": 2048,
  "vendor": "openai_compatible",
  "context_window": 32768,
  "stream": true
}
```

API Key 的注入方式见 §5（**当前只能通过 Runtime 环境变量**，这是 V1 的边界）。

---

## 3. MCP Server 配置

### 3.1 支持范围（先说限制）

| 传输 | 状态 |
|---|---|
| `http` | ✅ 支持（建 + 工具发现） |
| `stdio` | ❌ **V1 不交付**（Schema 层直接拒绝） |
| `sse` | ❌ **V1 不交付**（Schema 层直接拒绝） |

实测拒绝行为：

```json
{"error":{"code":"VALIDATION_ERROR",
          "details":{"fields":[{"loc":["body","transport"],
            "msg":"Value error, MCP stdio 传输在 V1 不交付（见 docs/schema_deviations.md）；请使用 http"}]}}}
```

### 3.2 创建 http MCP Server

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/mcp-servers \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"mock-mcp-http","transport":"http","endpoint":"http://mock-mcp:8091/mcp",
       "risk_level":"read_only","settings":{"allowed_tools":[],"write_approval":false}}'
```

实测 201：

```json
{"id":"4c0e2ff8-...","name":"mock-mcp-http","transport":"http",
 "endpoint":"http://mock-mcp:8091/mcp","risk_level":"read_only",
 "settings":{"allowed_tools":[],"write_approval":false},
 "allowed_tools":[],"tools":[],"tool_cache_version":0}
```

### 3.3 工具发现

```bash
curl -s -b /tmp/fa.cookies -X POST \
  http://127.0.0.1:18000/api/v1/mcp-servers/<server_id>/discover \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

- 结果按 `tool_cache_version` 缓存，发现失败**不覆盖**旧缓存（返回 `502 MCP_DISCOVERY_FAILED`）；
- `risk_level`：`read_only` / `business_write` / `privileged`；写工具默认需要审批。

> **`endpoint` 语义（AUD-006）**：它是**完整 JSON-RPC 端点**（示例里的 `…/mcp`），
> 不是前缀。只写 `http://mock-mcp:8091` 时自动补 `/mcp`（兼容历史简写）；写成前缀
> （如 `http://mock-mcp:8091/api`）会**原样**请求 `/api` —— 发现返回 404、工具面为空，
> 且**不会再**自动追加 `/mcp`。完整归一矩阵与升级注意见 `05_runtime.md §2.4`。
> URL 内嵌 `user:pass@` 在创建期即 `400 INVALID_URL`；查询串不会进 502 报文与审计
> （脱敏为 `?…`）。发现失败同样写审计（`mcp.server.discover` / `outcome=failure`，
> 独立提交，审计面可见）。

`settings` 允许的键：`allowed_tools`、`write_approval`、`connect_timeout_ms`、`call_timeout_ms`、
`discover_cache_ttl_seconds`、`env`、`working_dir` 等（其余键会被拒绝）。

---

## 4. 企微 Channel 配置

### 4.1 允许的 settings 键（**严格白名单**，写错键直接 400）

| channel_type | 允许的 settings 键 |
|---|---|
| `wecom` | `bot_id`、`long_connection_url`、`outbound_url`、`bot_secret_ref`、`secret_env`、`allowed_users`、`allowed_groups`、`require_mention`、`ack_message`、`max_segment_chars`、`write_approval_required`、`approvers`、`approval_ttl_seconds`、`dedupe_ttl_seconds`、`reconnect_max_seconds`、`heartbeat_seconds`（`app_id`/`agent_id` 为兼容旧配置的 deprecated 键，长连接模式不消费） |
| `web` | `allowed_users`、`require_mention`、`ack_message`、`max_segment_chars` |
| `cli` | `ack_message`、`max_segment_chars` |
| `other` | `allowed_users`、`require_mention`、`ack_message`、`max_segment_chars` |

错误示范（实测）：

```bash
-d '{"name":"wecom-bad","channel_type":"wecom","settings":{"corp_id":"x"}}'
# {"error":{"code":"INVALID_CHANNEL_SETTING","message":"未知设置: ['corp_id']"}}
```

`long_connection_url` **必须是 ws/wss URL**（不是 http/https）；真实企微智能机器人长连接网关是
`wss://openws.work.weixin.qq.com`（专用 ws 网关，不是 `https://qyapi.weixin.qq.com/cgi-bin/websocket`）：

```bash
# 错：https://... / http://... → 400
# {"error":{"code":"INVALID_URL","message":"long_connection_url 必须是 ws/wss URL"}}
# 对：wss://openws.work.weixin.qq.com（真实部署）/ ws://127.0.0.1:8092/ws（协议级 Mock）
```

口径说明（前端对齐）：**键白名单/类型/范围** 错误 → 400 `INVALID_CHANNEL_SETTING`；
**端点 scheme 不符 / URL 内嵌凭据 / 指向链路本地或云元数据地址** → 400 `INVALID_URL`，
消息首段即出错的设置键名（如 `long_connection_url`、`outbound_url`）。

留空 = 该 Runtime 不做长连接（仅出站）；凭据解析顺序（v1.3.1 方案乙，人类裁决）：

1. `settings.bot_secret_ref` **优先**：填 Console「密钥管理」里保存 bot secret 的密钥名称
   或密钥 id。Console 在 `CONFIG_FETCH` 应答的 `secrets` map 里注入明文（与
   `provider.api_key_ref` 同口径），Runtime 落 0600 `secrets.json` 后动态解析 ——
   **新增通道/轮换密钥不需要改容器 env、重启容器，也不需要动 node provisioning 的
   `ENV_KEYS` 白名单**（那是「节点上自动建的容器拿不到 `FA_WECOM_*`」的根因）；
2. `secret_env`（旧配置兼容）：**没有** `bot_secret_ref` 时才读容器环境变量
   （默认 `FA_WECOM_BOT_SECRET`）；旧部署可继续用。

写了 `bot_secret_ref` 就 fail-closed：解析不到即 `credential_missing`
（`last_error=SECRET_REF_UNRESOLVED:<ref>`），**绝不**回落 `secret_env`/别的密钥；
回执/日志/快照只出现引用名，绝不出现明文。参考名写错在写入/发布侧就报
`400/409 SECRET_REF_NOT_FOUND`（引用可填名称或 id）。

> **轮换的传播面（v1.3.1 审查 MINOR-1，运维必读）**：密钥只在 `CONFIG_FETCH` 时注入
> （Runtime 侧写 0600 `secrets.json`），而下发只在 `desired_version_id != applied_version_id`
> 时发生。所以**在 Console 点「轮换」本身不会把新值推给正在运行的 Runtime**，
> `drift_service.correct(action="reapply")` 把 desired 置回同一版本也**不会**开单。
> 轮换 bot secret 之后必须**发布/下发一次配置**（`publish` 或新建一个版本，body 可以完全
> 相同）才会产生 `CONFIG_DESIRED → CONFIG_FETCH → 新值`；否则 Runtime 会一直用旧值重连失败
> （通道进 `reconnecting`，`last_error` 可见），直到下次发布。详见 §5.4。

### 4.2 正确创建示例（实测 201）

单 Runtime 部署可省略 `runtime_id`（自动归属唯一 Runtime）；多 Runtime 必须显式指定，
否则 400 `CHANNEL_RUNTIME_REQUIRED`；同一 `bot_id` 只允许登记一次，跨 Runtime 重复登记
返回 409 `CHANNEL_BOT_CONFLICT`。

```bash
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/channels \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{
    "name":"wecom-test",
    "channel_type":"wecom",
    "runtime_id":"<runtime_id>",
    "settings":{
      "bot_id":"<企微智能机器人 BotID>",
      "long_connection_url":"wss://openws.work.weixin.qq.com",
      "bot_secret_ref":"<密钥管理里的 bot secret 名称或 id>",
      "secret_env":"FA_WECOM_BOT_SECRET",
      "allowed_users":["zhangsan"],
      "require_mention":true,
      "write_approval_required":true
    },
    "secret_ref_id":"<secret_id>"
  }'
```

实测响应：

```json
{"id":"b62d8263-...","name":"wecom-test","channel_type":"wecom","runtime_id":"<runtime_id>",
 "settings":{"allowed_users":["zhangsan"],"require_mention":true,"write_approval_required":true,
             "bot_id":"<…>","long_connection_url":"wss://openws.work.weixin.qq.com",
             "bot_secret_ref":"<密钥名称或 id>","secret_env":"FA_WECOM_BOT_SECRET"},
 "secret_ref_id":"c0c544ec-...","secret_configured":true}
```

### 4.3 长连接协议（Runtime 侧，真实企微智能机器人协议）

Runtime 按企业微信官方 SDK（`WecomTeam/wecom-aibot-python-sdk` 1.0.1，Node 侧
`@wecom/aibot-node-sdk` 1.0.6）实现订阅式长连接（MINOR-10：旧文档误引第三方移植包
`wecom-aibot-sdk-python` 0.1.7）：

1. 连 `wss://openws.work.weixin.qq.com`；
2. 发 `{"cmd":"aibot_subscribe","headers":{"req_id":"aibot_subscribe_<…>"},"body":{"bot_id":…,"secret":…}}`，
   服务端用**同一 req_id** 回 `errcode=0`；
3. 空闲时发 `{"cmd":"ping","headers":{"req_id":"ping_<…>"}}`，连续 2 次无 ack 判定链路已死并重连（≤30s 退避）；
4. 收 `aibot_msg_callback`（消息体在 `body`：`msgid/chattype/from.userid/chatid/text.content/...`）；
5. 回包 `{"cmd":"aibot_respond_msg","headers":{"req_id":"<原回调 req_id>"},"body":{"msgtype":"text","text":{"content":…}}}`；
   回包不带原 req_id 会被服务端拒绝（协议级 Mock 同样返回 `errcode=40003`）；
6. 主动发送用 `{"cmd":"aibot_send_msg","body":{"chatid":…,"msgtype":"text",…}}`；
7. 同 bot 的新连接上线会把旧连接踢下线（`aibot_event_callback` 的 `disconnected_event`），
   被踢方**不再重连**，避免两个实例互踢。

> 就绪检查（readiness）里有一条：**本 Runtime 归属的企微 Channel 存在、但 Runtime 未声明
> `wecom_ws` 能力 → blocker**。当前 Runtime 构建默认声明该能力；未归属到某 Runtime 的通道
> 不会影响该 Runtime 的就绪评估，多 Runtime 下历史未归属通道还会产生
> `CHANNEL_RUNTIME_UNASSIGNED` 警告，请尽快为其显式指定 `runtime_id`。

### 4.4 企微内文本指令审批（v1.1.1 F3 P0）

高危调用（`privileged`，如 `local_exec`）挂起时，Runtime 回执里会给出**真正可用的批准入口**：

```
该任务涉及业务写入，需人工审批后才能执行。
approval_id=<uuid>
在企微回复「批准 <uuid>」即执行，回复「拒绝 <uuid>」即取消（15 分钟内有效；仅本通道审批人可用）。
待执行工具：local_exec（风险级 privileged…）
```

- 入站识别：`批准/同意/通过/拒绝/驳回 <approval_id>`，兼容 `/approve`、`/reject`、`APPROVE`、`DENY`
  （单号 6~64 位 `[A-Za-z0-9_-]`，动作词必须在句首；「批准这个方案」这类业务话术不会被误吞）；
- 命中后直接走与 Console 完全相同的 `WeComChannel.approve()`（`ApprovalStore.decide` 落库 →
  原子 `claim` → 签审批凭据重放那批工具调用），**指令文本不再进 agent LLM**；
- 授权：Channel 设置 `approvers: ["企微userid=Console用户名", …]`；名单外用户回执
  「不在本通道审批人名单内」且审批保持 `pending`。**留空 = 回落 `allowed_users`**；
- **会话者模式（v1.3.5 FIX-CONVERSATION-APPROVAL，人类裁决）**：`approvers` 与
  `allowed_users` **都留空时不设权限**——任何入站会话用户都能审批，`decided_by` 记其企微
  userid（「谁用企微会话谁就能审批」）。v1.3.4 在两者皆空时 fail-closed（`NOT_APPROVER`），
  现网表现为「卡片不弹、文本审批也被拒」，只能去 Console 批；现在与 D9「空白名单放行入站」
  同口径。**生产建议**：多人团队仍显式配置 `approvers`，把「能触发」和「能审批」分开；
- 防重放：终态（已批准/已拒绝/已执行）再次回复 → 「已处理过」，绝不重复执行；超过
  `approval_ttl_seconds`（默认 900，60~86400）的指令一律拒绝；
- 审计：审批项落 `decided_by`（映射到的 Console 用户名）+ `decided_via=wecom_command|wecom_card` +
  `decided_actor`（企微 userid）+ `decision_msg_id`，执行成功再落 `executed_at`，
  `GET /api/v1/channels/{id}/approvals` 可直接核验「谁在企微批了什么、何时执行」；
  **企微决策同时写 Console `fa_audit_events` 的 `channel.approve`**（卡片/文本/四眼自批
  拒绝都留痕，detail 带 `source=wecom_card|wecom_command` / `decided_by` / `approval_id` /
  决策结果），与 Console UI 决策**同源同格式同窗口**（`GET /api/v1/audit-events?action=channel.approve`）。
  Console UI 决策同样落 `decided_via=console` + `executed_at`（v1.3.1 AUDIT-FIX P2-1/P3-2）。

```bash
# 通道上登记审批人（企微 userid=Console 用户名）
curl -s -b /tmp/fa.cookies -X PUT http://127.0.0.1:18000/api/v1/channels/<channel_id> \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"settings":{"approvers":["zhangsan=alice"],"approval_ttl_seconds":900}}'
```

> 边界（v1.1.1 最小修复）：企微文本审批在 Runtime 内完成决策与留痕，**不经过 Console RBAC**；
> 「Runtime → Console 统一决策端点（设备凭据 + `channels:write`）」与「过期派生状态」按 v1.2 F3
> 设计（`docs/design/v1.2/03_wecom_approval_card.md` §4/§6.4）落地。**Runtime 侧四眼**已由
> `require_four_eyes` 落地（见 §4.5，卡片/文本共用）；Console 侧 RBAC 四眼是另一套
> （`confirmation_service`），两者不互相替代。

### 4.5 企微原生审批卡片（v1.3.1 F3 P1，U1–U4 真机取证后）

审批挂起时，Runtime 在文本回执之外向**审批人**（`approvers` → 留空回落 `allowed_users`
→ 两者皆空时为**本次会话发起者**；v1.3.5 FIX-CONVERSATION-APPROVAL）发送
`button_interaction` 模板卡片（`aibot_send_msg` + `msgtype=template_card`）：

- 一卡一单：单审批人 `task_id = approval_id`；多审批人时第 2 人起为 `<approval_id>-<n>`，
  映射落审批项 `card_tasks`（同 bot `task_id` 不可重复，真机约束）。**刷新/补发是
  `aibot_send_msg` 新消息**，必须派生新 `task_id`（`<原 task_id>#r<n>`，序号随审批项
  `card_task_seq` 单调落盘），否则真机会按「同 bot 不可重复」静默拒发。
- 卡片只含：任务摘要（≤200 字）、风险级、工具名、**参数 sha256 前 8 位**、有效期窗口；
  **不含参数值/令牌**（D13）。
- 点击回调：`aibot_event_callback` / `eventtype=template_card_event`，字段
  `body.event.template_card_event.{card_type,event_key,task_id}` + `body.from.userid`；
  `event_key` = `approve`/`reject`，与文本指令共用 `WeComChannel.approve()` 决策入口
  （`decided_via=wecom_card`，`decided_actor=企微 userid`）。
- 5 秒回帧：回 `aibot_respond_update_msg` + 事件原 `req_id` + `response_type=update_template_card`
  + **同类型完整卡片**（`task_id` 与事件一致；退化成 text_notice 会 40058）。审批执行可能超过
  5 秒：3.5 秒预算内完成则回最终状态卡，超时先回「处理中」，完成后用 `aibot_send_msg` 补发
  最终状态卡。
- 幂等：事件先落 `wecom_card_events.json`（`msgid` 唯一）再决策；同一事件重放只回状态卡；
  不同 `msgid` 的重复点击由审批状态机返回 `already_decided`，**不会重复执行**。
- 离线：长连接断开时 Console `GET /api/v1/channels/{id}/status` 的 `card_attention=offline`
  （`approval_card.attention` 同值）为醒目告警；重连后按 `approval_id` 状态刷新卡片
  （已过期/已执行/已拒绝），离线期间的点击不补投（真机 §5.5）。
- 四眼（`require_four_eyes`，默认 `false`）：开启后**发起人不能审批自己发起的任务** ——
  卡片点击与文本指令共用同一判定，自批回执「四眼原则已开启…」且审批单保持 `pending`
  （拒绝原因 `SELF_APPROVAL_FORBIDDEN`）。发起人身份取审批项 `user_id`（企微 userid），
  先经 `approvers` 映射成 Console 账号再与 `decided_by` 比较。默认关闭（设计 D9：
  单人小团队开启后无人可批）；V1.3.1 F3 P1 FIX 起真正生效。
  **与会话者模式的关系**（v1.3.5）：四眼在无白名单时照旧生效——卡片发给发起者，但发起者
  点不动，必须由**第二个企微会话用户**批准；单账号部署同时开四眼 = 确实无人可批，部署侧
  须二选一（关四眼，或用第二个企微账号）。四眼不会因为「会话者模式」而被绕过。
- 开关：`approval_card_enabled=false` 回退 P0 文本指令审批；默认只推 `privileged`，
  `approval_card_business_write=true` 时 `business_write` 也推卡。

**部署 checklist（约束5，明文 userid 前置条件）**：智能机器人**必须由企业超级管理员创建**，
否则事件里的 `from.userid` 是加密 userid，`approvers` 映射会全部 miss（fail-closed 全拒）。
上线前用测试企业点一次卡片，确认 `from.userid` 为**明文**（≤64 字符、与通讯录 userid 一致）；
若为加密长串，Runtime 会回「身份无法识别（加密 userid）」并拒绝决策 —— 此时改用 Console 审批，
或按官方 `path/101521` 接入加密 userid 转换（P1 未实现）。

```bash
# 开启/关闭原生卡片（默认开启）
curl -s -b /tmp/fa.cookies -X PUT http://127.0.0.1:18000/api/v1/channels/<channel_id> \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"settings":{"approval_card_enabled":true,"approval_card_business_write":false}}'
```


---

## 5. SecretRef 密钥注入（测试凭证 → 加密存储）

### 5.1 设计

| 项 | 说明 |
|---|---|
| 加密算法 | AES-256-GCM（每次加密新随机 nonce） |
| 主密钥 | 环境变量 `FA_MASTER_KEY`（≥32 字符），**不落库/不进备份** |
| 落库内容 | 密文 + nonce + `key_version` + 算法名 |
| 列表/导出 | 只返回 `name`/`algorithm`/`key_version`/`fingerprint`/`configured`，**永不返回明文** |
| 取明文 | 仅 `POST /api/v1/secrets/{id}:reveal`（`system_admin` + 写审计 `secret.reveal`） |
| 引用方式 | 资源清单里的 `secret_ref_id`（provider-preset / mcp-server / channel） |

### 5.2 从测试凭证文件注入

```bash
# 1) 凭证放文件，不要放命令行历史
install -m 600 /dev/null /opt/flash-agent/secrets/provider.key
printf '%s' '<你的测试 API Key>' > /opt/flash-agent/secrets/provider.key

# 2) 通过 API 加密入库（值只在请求体里出现一次）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/secrets \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d "{\"name\":\"provider-key\",\"value\":\"$(cat /opt/flash-agent/secrets/provider.key)\"}"

# 3) 立刻删除明文文件
shred -u /opt/flash-agent/secrets/provider.key 2>/dev/null || rm -f /opt/flash-agent/secrets/provider.key
```

实测 201 响应（**没有 `value` 字段**）：

```json
{"id":"c0c544ec-...","name":"docs-provider-key-...","algorithm":"AES-256-GCM",
 "key_version":1,"fingerprint":"855d93e9bed2","configured":true,
 "rotated_at":null,"created_at":"2026-11-20T01:32:52.326570Z","value":null}
```

### 5.3 验证脱敏与取明文

```bash
# 列表：value 必须为 null
curl -s -b /tmp/fa.cookies http://127.0.0.1:18000/api/v1/secrets

# 取明文（system_admin + 审计）
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/secrets/<secret_id>:reveal \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

实测验证结论：

| 检查 | 结果 |
|---|---|
| 列表 `value` | `null`（脱敏）|
| reveal 返回值长度 | 22 = 原文长度 22 |
| reveal 返回值 SHA-256 | 与原文一致（`api_sha_match=True`）|
| 审计 | 产生 `secret.reveal` 事件 |

> 提示：`reveal` 是我们自己用 sha256 比对确认的 —— 终端/日志里看到的密钥样式字符串可能被
> 中间层脱敏，**不要用"肉眼看长度"来判断是否完整**。

### 5.4 轮换与 rekey

```bash
# 单条轮换
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/secrets/<id>/rotate \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"value":"<新密钥>"}'

# 主密钥轮换后，把全部密文迁移到新版本
curl -s -b /tmp/fa.cookies -X POST http://127.0.0.1:18000/api/v1/secrets:rekey \
  -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF"
```

主密钥轮换的完整步骤见 `02_console.md` §3.3。

> **⚠️ 轮换「即时生效」的实现边界（v1.3.1 审查 MINOR-1）**：`rotate` 只改库内密文，
> **不触碰任何 Runtime 指针**，也不产生下发 —— 运行中的 Runtime 不会重新取到新值。
> 让新值真正生效需要在轮换后**发布/下发一次配置**（`publish` 新版本，或任何把
> `desired_version_id` 推进的发布动作）；仅 `reapply` 同版本不产生 `CONFIG_DESIRED`。
> 企微 bot secret 的运维口径见 §4.1 的「轮换的传播面」。

### 5.5 绑定关系（secret-bindings）

`secret_ref_id` 是"资源引用密钥"，另有显式的绑定表用于更细的用途绑定：

```bash
curl -s -X POST http://127.0.0.1:18000/api/v1/secret-bindings \
  -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' -H "X-CSRF-Token: $CSRF" \
  -d '{"secret_id":"<id>","resource_type":"runtime","resource_id":"<runtime_id>","purpose":"provider_api_key"}'
```

删除密钥前必须先解绑（否则 `409 SECRET_IN_USE`）。

> v1.3.1（审查 MINOR-2）：删除守卫与「引用清单」同源（`GET /api/v1/secrets/{id}/referrers`），
> 除 FK 列（provider/mcp/channel 的 `secret_ref_id`）外**还扫通道 `settings.bot_secret_ref`**
> —— 正被企微通道引用的密钥会显示为 `channel` 引用，删除返回 `409 SECRET_IN_USE`。
> 此前这种非 FK 引用既不显示也不拦，删掉后该 Runtime 的整份 `CONFIG_FETCH` 会变成
> `409 CONFIG_INVALID`（连无关修复一起卡住）。要删先改通道设置里的引用或删除通道。

### 5.6 `api_key_ref` 已接线（DEF-PV001-01 修复后，统一口径）

修复前（PV-001 实测）：配置体 `provider.api_key_ref` 只是占位，Runtime 只读
`provider.api_key`（schema 禁止）与 `FA_PROVIDER_API_KEY`，因此**测试中心 L2/L4 对带密钥端点恒 401**
（生产 `/v1/execute` 靠 env 正常，测试路径拿不到 → 同一 Runtime 上「生产通、测试不通」）。

修复后的实际链路（生产与测试中心**同一口径**）：

| 环节 | 行为 |
|---|---|
| 配置体 | `provider.api_key_ref` = Console 密钥管理里的 SecretRef **名称**（仍禁止明文 `api_key`） |
| Runtime 取值 | `POST /api/v1/runtimes/self/provider-secrets:resolve`，设备凭据（`X-Device-Credential`）鉴权；Cmd 只放行该 Runtime **生效配置里引用过**的引用名，逐次审计 `secret.resolve`（不含明文），响应 `no-store` |
| 解析顺序 | `provider.api_key`（内部）→ 显式注入 → `api_key_ref`（密钥管理取值）→ `FA_PROVIDER_API_KEY`；引用失败会回落 env 并在结果里如实标注来源 |
| 注入 | 解析出的值以 `Authorization: Bearer *** 发给上游；**无引用且无 env 时不发该头**（无密钥端点不回归） |
| 可观测 | 测试结果带 `provider_auth = {source, api_key_ref, resolved, configured}`（**无明文**） |

实测（本机 Console+Runtime 全真实链路，端点 `192.168.112.241:8085/v1`，密钥值不回显）：
L2 Provider / L4 Agent E2E / 生产 `/v1/execute` 均通过且 `source=api_key_ref`；
无密钥 Mock 端点 L2 通过且 `source=none`；坏密钥 → 401 如实失败
（证据 `docs/evidence/def_pv001_fix/probe.json`，回归 `tests/test_def_pv001_provider_secret_ref.py`）。

**互补的推送路径（媒体批 M2）**：Console 亦可在 `CONFIG_FETCH` 应答附加独立 `secrets` 字段
（引用名 → 明文），Runtime 落盘 `<state>/secrets.json`（0600），配置体仍是引用；
`provider.vision.api_key_ref` / `providers[].api_key_ref` 同样按引用取密钥。
**vision 密钥独立隔离（M2/M2b）**：视觉旁路只用 vision 自己的密钥（`FA_VISION_API_KEY` 或
vision 引用），跨端点绝不回落主模型密钥；inline vision 变体同口径。
明文 `api_key` 进配置体被 Schema 拒绝（`additionalProperties: false`），永不进版本快照/导出。

运维仍可继续用环境变量注入（兼容旧部署）：

```bash
# 环境变量方式（不落盘明文、不回显、不进命令行历史）
export FA_PROVIDER_API_KEY="$(cat /opt/flash-agent/secrets/provider.key)"
docker run -d ... -e FA_PROVIDER_API_KEY="$FA_PROVIDER_API_KEY" flash-agent-runtime:0.1.0
```

边界：视觉（`provider.vision.api_key_ref`）已进入 Console 侧放行集合；Runtime 视觉旁路
**只用 vision 自己的密钥**（`FA_VISION_API_KEY`/vision 引用），跨端点不回落主模型密钥（M2/M2b 已修复）。

---

## 6. 未交付能力清单（不要按"已支持"去用）

| 能力 | 状态 | 依据 |
|---|---|---|
| MCP `stdio` / `sse` 传输 | ❌ V1 不交付 | `console/api/schemas.py`（`McpServerCreate` validator） |
| 配置体 `api_key_ref` 自动解析 | ✅ 已接线（DEF-PV001-01 统一口径） | Runtime 经设备凭据 `POST /api/v1/runtimes/self/provider-secrets:resolve` 取值，生产与测试中心共用 `runtime/provider_credentials.resolve_provider_api_key`；`FA_PROVIDER_API_KEY` 仍作兼容兜底；vision 密钥独立隔离（M2/M2b） |
| 浏览器侧 `/api/v1/ws/events` | ❌ 不交付 | 前端降级为轮询（`src/utils/jobEvents.ts`） |
| 真实企微长连接（生产接入） | 部署后实测（R2） | Runtime 已实现真实协议（`aibot_subscribe`/`ping`/`aibot_msg_callback`/`aibot_respond_msg`，见 §4.3）；测试环境只用协议级 Mock（`mocks/mock_wecom.py`），真实凭据只在部署环境注入 |
| 企微 `corp_id` 等非白名单键 | ❌ 不支持 | 白名单校验（实测 `INVALID_CHANNEL_SETTING`） |

---

## 7. `.env.example` 节选

两份文件分工明确：**compose 变量**（`deploy/.env`）控制容器编排；**应用变量**（`.env`）控制进程行为。
以下 §7.1 为 compose 层模板的**节选**（包含构建源覆盖入口，但未列出全部配置项，例如
`FA_ALLOWED_ORIGINS`）；完整可用项以仓库 `deploy/.env.example` 为准。
生产建议把所有真实取值放在外部 `--env-file` 里，仓库只留空模板。
PG 口令同样只经外部 env/secret 注入：文档、工单、证据里只允许 `<password>` / `***` 占位符，
`secret/pg.env` 之类的真实凭据**不得**抄进任何文档。

### 7.1 `deploy/.env`（compose 层）

```bash
# ---- PostgreSQL（v1.1 唯一数据库；compose 用 ${FA_PG_PASSWORD:?} 强制注入）----
# 口令要求：≥16 位随机串，生成方式 openssl rand -hex 24
FA_PG_USER=flashagent
FA_PG_DB=flashagent
FA_PG_PASSWORD=                       # 只放外部 env/secret；不要提交真实口令
# 数据库镜像（默认 dockerproxy.net/pgvector/pgvector:pg16；版本须与 Console 预检/客户端大版本一致）
# FA_PG_IMAGE=dockerproxy.net/pgvector/pgvector:pg16
# 开发拓扑走 compose 内网明文时置 1（启动期打印 WARNING）；生产禁止，且 DSN 必带 sslmode=require
# FA_ALLOW_INSECURE_PG=1

# ---- 构建源覆盖（留空即使用 compose/Dockerfile 国内默认；国际回退/自建 HTTP 源按需取消注释）----
# Python 基础镜像默认 dockerproxy.net/library/python:3.13-slim
# FA_BASE_IMAGE=
# pip 索引默认 https://mirrors.aliyun.com/pypi/simple
# FA_PIP_INDEX=
# pip trusted-host 默认 mirrors.aliyun.com；自建 HTTP PyPI 时设为对应主机
# FA_PIP_TRUSTED_HOST=
# Debian apt 默认 https://mirrors.aliyun.com
# FA_APT_MIRROR=
# PGDG 仓库默认 https://mirrors.cloud.tencent.com/postgresql/repos/apt
# FA_PGDG_MIRROR=
# PGDG key 默认 https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc
# FA_PGDG_KEY_URL=
# PG 客户端大版本默认 16；升级时需同步 PG 服务镜像 tag
# FA_PG_MAJOR=

# ---- 必填（缺失时 compose 直接报错）----
FA_RUNTIME_INTERNAL_TOKEN=            # openssl rand -hex 32
FA_NODE_ACTION_TOKEN=                 # openssl rand -hex 32
FA_MASTER_KEY=                        # openssl rand -base64 48（≥32 字符）

# ---- 可选覆盖 ----
FA_MASTER_KEY_VERSION=1
FA_SESSION_SECRET=                    # openssl rand -hex 32（≥32 字符）
FA_BOOTSTRAP_ADMIN_USERNAME=admin
FA_BOOTSTRAP_ADMIN_PASSWORD=
FA_CONSOLE_PORT=18000
FA_MOCK_LLM_PORT=18090
FA_MOCK_MCP_PORT=18091
FA_RUNTIME_ID=runtime-dev-1
FA_NODE_ID=node-dev-1

# ---- Node 操作容器用的 Docker API（必须 TLS）----
FA_NODE_DOCKER_API=
# Docker API 客户端证书（mTLS）：三项都是容器内路径，必须同时配置（Docker 26 的 --tls 要求客户端证书）
# 宿主证书目录（compose 默认 ./docker-tls）只放 ca.pem/client-cert.pem/client-key.pem，不带 ca-key.pem
FA_NODE_DOCKER_TLS_DIR=
FA_NODE_DOCKER_TLS_CA=
FA_NODE_DOCKER_TLS_CERT=
FA_NODE_DOCKER_TLS_KEY=
SSL_CERT_FILE=

# ---- 仅本地开发/单测可放行无口令内部管理口（生产禁止）----
# FA_ALLOW_INSECURE_INTERNAL=1
```

### 7.2 `.env`（应用层，Console/Runtime/Node 共用一份模板）

```bash
# ===== Console =====
FA_ENV=development                     # production 会触发安全强校验
FA_LOG_LEVEL=INFO
FA_DATABASE_URL=postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require
# 无默认值：缺失 / 非 postgresql 方言 → deploy/entrypoint-console.sh exit 2（fail-closed）
# compose 里由 FA_PG_* 拼出；外部 PG 用 override 覆盖 console.environment.FA_DATABASE_URL
# 非 localhost 缺 sslmode=require（或 verify-ca/verify-full）会被启动预检拒绝
FA_BACKUP_DIR=/data/backups
FA_SESSION_SECRET=                     # ≥32 字符，生产随机
FA_SESSION_TTL_SECONDS=28800
FA_COOKIE_SECURE=false                 # TLS 环境必须 true
FA_COOKIE_DOMAIN=
FA_SESSION_COOKIE_NAME=fa_session
FA_CSRF_COOKIE_NAME=fa_csrf
FA_CSRF_HEADER_NAME=X-CSRF-Token
FA_SESSION_TOUCH_INTERVAL_SECONDS=60
FA_ALLOWED_ORIGINS=http://localhost:5173,http://localhost:8000
FA_LOGIN_RATE_LIMIT_WINDOW=300
FA_LOGIN_RATE_LIMIT_MAX=5
FA_MAX_REQUEST_BODY_BYTES=1048576

# 引导（首次）
FA_BOOTSTRAP_ADMIN_USERNAME=admin
FA_BOOTSTRAP_ADMIN_PASSWORD=

# 主密钥（SEC-004：必须外部注入）
FA_MASTER_KEY=
FA_MASTER_KEY_VERSION=1
FA_MASTER_KEY_PREVIOUS=
FA_MASTER_KEY_PREVIOUS_VERSION=

# 控制通道
FA_CONTROL_ENABLED=true
FA_CONTROL_HEARTBEAT_INTERVAL_SECONDS=15
FA_CONTROL_OFFLINE_THRESHOLD_SECONDS=45
FA_CONTROL_TICK_INTERVAL_SECONDS=0.5
FA_CONTROL_COMMAND_TTL_SECONDS=60
FA_CONTROL_MESSAGE_RETENTION_SECONDS=3600
FA_CONTROL_MAX_ATTEMPTS=2
FA_METRICS_BUCKET_SECONDS=60
FA_METRICS_RETENTION_DAYS=30

# 磁盘保护（PG 模式不做写前空间阻断：这两项只是告警/就绪阈值；
# 真正写不下由 DB 返回 53100/53200 → 507 STORAGE_FULL）
FA_MIN_FREE_DISK_BYTES=52428800        # 50 MiB：/ready 的 storage.low_space + 备份闸门
FA_MIN_FREE_DISK_MB=50                 # 50 MiB：PG 下仅告警线（v1.0 为写前预检）
FA_STORAGE_GUARD_ENABLED=true

# 开发期模型默认（真实配置走控制面）
FA_PROVIDER_BASE_URL=http://mock-llm:8090/v1
FA_PROVIDER_MODEL=mock-small
FA_PROVIDER_API_KEY=
FA_PROVIDER_DISCOVERY_TIMEOUT_MS=5000   # CR-003 模型发现默认上游超时（毫秒，1000~600000）
FA_RUNNER_MODE=flash

# ===== Runtime =====
FA_RUNTIME_ID=
FA_RUNTIME_NAME=
FA_CONSOLE_URL=http://console:8000
FA_CONSOLE_WS_URL=
FA_ENROLLMENT_TOKEN=
FA_RUNTIME_STATE_DIR=/data             # 必须 /data（不是 FA_RUNTIME_CONFIG_DIR！）
FA_RUNTIME_WORKSPACE=/workspace
FA_RUNTIME_INTERNAL_TOKEN=             # /v1/execute 口令，缺失即 401
FA_HEARTBEAT_INTERVAL_SECONDS=15
FA_TELEMETRY_INTERVAL_SECONDS=5
FA_RECONNECT_BASE_SECONDS=0.5
FA_RECONNECT_MAX_SECONDS=30
FA_CONFIG_HEALTH_WINDOW_SECONDS=30
FA_CONFIG_HEALTH_FAILURE_THRESHOLD=3
FA_DRAIN_TIMEOUT_SECONDS=10
FA_ALLOW_WRITE_TOOLS=0
FA_MOCK_MCP_URL=http://mock-mcp:8091
FA_EFFECT_LEDGER_MAX_ENTRIES=2000

# ===== Node =====
FA_NODE_ID=
FA_NODE_NAME=
FA_NODE_HOST_LABEL=
FA_NODE_ENROLLMENT_TOKEN=
FA_NODE_STATE_DIR=/data
FA_NODE_ACTION_TOKEN=                  # /actions 口令，缺失即 401
FA_NODE_RUNTIME_CONTAINER=flash-agent-runtime
FA_NODE_RUNTIME_HEALTH_URL=http://runtime:8080/health
FA_NODE_RUNTIME_ID=
FA_NODE_ALLOWED_RUNTIMES=
FA_NODE_VERIFY_LABELS=1
FA_NODE_DOCKER_API=                    # 必须 tcp://host:2376 或 https://...
# mTLS 客户端证书（Docker 26 的 --tls 要求客户端证书）：三项都是 Node 进程可见路径，必须成对/整套
FA_NODE_DOCKER_TLS_CA=                 # 例：/etc/docker/tls/ca.pem
FA_NODE_DOCKER_TLS_CERT=               # 例：/etc/docker/tls/client-cert.pem
FA_NODE_DOCKER_TLS_KEY=                # 例：/etc/docker/tls/client-key.pem（容器内 uid 10001 可读）
SSL_CERT_FILE=                         # 可选：/etc/docker/tls/ca.pem（容器内其它 TLS 客户端兜底）

# 仅本地开发：放行无口令内部管理口（生产禁止）
# FA_ALLOW_INSECURE_INTERNAL=1
```

---

## 代码依据

- 配置 Schema：`shared/protocols/config_schema.py`
- 配置发布/下发：`console/api/routes/configs.py`、`console/api/routes/config_m2.py`、`console/services/config_service.py`
- Provider 预设：`console/api/routes/resources.py`、`console/services/resource_service.py`
- MCP 限制与发现：`console/api/schemas.py`、`console/api/routes/resources.py`
- Channel 白名单：`console/services/resource_service.py`（`_CHANNEL_SETTINGS`）
- 密钥服务：`console/services/secret_service.py`、`console/security/secretbox.py`
- PG 连接与预检（DSN 方言、TLS、错误码）：`console/db/dialect/postgres.py`、`console/config.py`
- DSN 脱敏（日志/审计）：`shared/protocols/urls.py`（`redact_url`）
- Runtime 取密钥路径：`runtime/service.py`（`provider_conf.get("api_key")`）、`runtime/test_executor.py`
- 就绪检查中的企微能力项：`console/services/readiness_service.py`
