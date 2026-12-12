# 后端修复日志 —— 测试反馈第 1 轮（BUG-001 / CR-001 / CR-002 / CR-003）

- 日期：2026-11-20
- 依据：`/opt/data/projects/flash-agent/docs/test_feedback_round1.md`（人类实测反馈，优先级高于 requirements.md 原校验表）
- 工作目录：`backend/flash-agent-backend`
- 基线：`eb43c73`（前一轮部署文档同步）
- 分支：`main`（本地 commit，**未 push**）

---

## 1. BUG-001（阻断）：新增 Provider 报"未知选项: ['context_window_tokens', 'timeout_ms']"

### 1.1 根因

前端 `ProviderView.buildInput()` 提交的负载按需求 §6.4 使用规范字段名
`context_window_tokens` / `timeout_ms`；而后端 `console/services/resource_service.py`
的 ProviderPreset 白名单用的是另一套名字 `context_window` / `timeout_seconds`：

```python
_PROVIDER_OPTION_KEYS = frozenset({..., "timeout_seconds", "context_window", ...})
unknown = set(options) - set(_PROVIDER_OPTION_KEYS)
if unknown:
    raise ApiError(400, "INVALID_PROVIDER_OPTION", f"未知选项: {sorted(unknown)}")
```

于是 PV-003 的**标准配置项**被当成 PV-004 的"额外透传参数"判成未知键，创建必然失败。
不是前端"参数透传错误"，而是后端字段名与需求契约不一致（前后端各有一套名字）。

### 1.2 真实请求复现（修复前，真实 uvicorn Console + 真实 Mock LLM 进程）

```
POST /api/v1/provider-presets
{... "options": {"context_window_tokens": 32768, "timeout_ms": 120000, ...}}
→ HTTP 400
{"error":{"code":"INVALID_PROVIDER_OPTION",
          "message":"未知选项: ['context_window_tokens', 'timeout_ms']"},
 "request_id":"702629081429429b8611bd0c7d9beadc"}
```

与人类反馈（request_id `689b6bb617734ee481c6a254418ebef8`）的错误码与消息完全一致。

### 1.3 修复

把 PV-003 标准配置项升为**一等字段**，名字与范围只在一处定义：

| 文件 | 改动 |
|---|---|
| `shared/protocols/providers.py` | 新增 `OPTION_*` 常量、`PROVIDER_OPTION_FIELDS`（9 个规范字段）、`CONTEXT_WINDOW_TOKENS_RANGE`(2048~1048576)、`TIMEOUT_MS_RANGE`(1000~600000)、`canonicalize_provider_options()`（别名归一 + 秒→毫秒 + 冲突检测） |
| `console/services/resource_service.py` | 白名单改为 `frozenset(PROVIDER_OPTION_FIELDS)`；`validate_provider_options` 先归一别名再校验；`provider_payload` 读路径同样归一（历史行里存的是别名键）；未知键错误信息回列支持的标准字段 |
| `console/api/schemas.py` | `ProviderPresetCreate/Patch.options` 通过 `json_schema_extra` 把 9 个一等字段、取值范围、默认值写进 OpenAPI（服务端仍是校验权威：未知键仍 400 `INVALID_PROVIDER_OPTION`） |

契约方向（避免再次漂移）：

- **写入/响应只用规范名**：`context_window_tokens`、`timeout_ms`；
- **历史别名 `context_window` / `timeout_seconds` 仅作入参兼容**（秒自动 ×1000），
  别名与规范名同时出现且取值不一致 → 400 拒绝，不静默取一个；
- 真实未知键（如 `shell_command`、`extra_params.api_key`）仍然拒绝，PV-004 防线未放松。

### 1.4 复验（修复后，同一真实链路、同一负载）

```
POST /api/v1/provider-presets → HTTP 201
options = {"vendor":"openai_compatible","timeout_ms":120000,"max_tokens":4096,
           "temperature":0.7,"context_window_tokens":32768,"stream":true,
           "enable_thinking":false,"reasoning_effort":"none","extra_params":{},
           "capabilities":{...}}
```

证据文件：`/opt/data/profiles/backend_dev/cache/scratch/evidence/{before,after}/evidence.json`
（`before`: status 400；`after`: status 201；同一份脚本、同一份前端负载）。

复现脚本已入库可复跑：`scripts/evidence/test_feedback_round1_repro.py --label before|after`
（真实 uvicorn Console + 真实 Mock LLM 子进程；入库路径下重跑 `from_repo` 得到
201/201/201/201/200/200/200/502 的同一组结果）。上游错误分类证据脚本：
`scripts/evidence/test_feedback_round1_upstream.py`。

---

## 2. CR-001：密钥策略放宽

| 位置 | 原行为 | 现行为 |
|---|---|---|
| `console/services/secret_service.py` | `MIN_SECRET_LENGTH = 8`，短密钥 400 `SECRET_TOO_SHORT` | `MIN_SECRET_LENGTH = 1`；**无最小长度限制**；空字符串改为 `SECRET_VALUE_REQUIRED`，消息提示"无密钥场景请不绑定 secret_ref_id" |
| `console/api/schemas.py` | `SecretCreate/SecretRotate.value` `min_length=8` | 去掉 `min_length`（保留 8192 上限），空值由服务端给出可操作提示而不是 422 |
| Provider 无密钥路径 | 代码本就允许 `secret_ref_id=None`，但无用例守护 | 补用例固化：缺省 / 显式 null 均可创建，`secret_configured=false` |

**设计取舍**：空字符串不视为"无密钥"。存空密文会让"到底配没配密钥"无法区分，
且下游会发出 `Authorization: Bearer ` 这类脏请求；无密钥的语义由"不绑定密钥引用"表达。

---

## 3. CR-002：上下文窗口上限 1M

| 项 | 原 | 现 |
|---|---|---|
| `context_window_tokens` | 后端 1024~1048576（字段名还是 `context_window`） | **2048~1048576**（与需求 §6.4/CR-002 对齐，字段名规范为 `context_window_tokens`） |
| `timeout_ms` | 1~600 秒（`timeout_seconds`） | **1000~600000 毫秒** |
| OpenAPI | 无 options 字段说明 | `ProviderPresetCreate/Patch.options` 显式声明范围与默认值 |

范围常量单点定义在 `shared/protocols/providers.py`，Console 校验与 OpenAPI 同源，
不会再出现"文档 1M、代码 256K"这类漂移。

**未动的边界**：Runtime 配置层 `provider.context_window`（`shared/protocols/config_schema.py`）
维持原契约（1024~1048576）。它是 Runtime 侧配置字段，不是 ProviderPreset 表单字段；
本轮 CR-002 只改后者（并让 Console 的 ProviderPreset 与需求 §6.4 一致）。

---

## 4. CR-003：模型发现端点（PV-005 落地）

### 4.1 端点

`POST /api/v1/provider-presets/discover-models`

| 入参 | 说明 |
|---|---|
| `base_url` | 未保存场景（含版本段，如 `http://llm:8000/v1`）；与 `preset_id` 互斥 |
| `preset_id` | 已存 preset，复用其 `base_url` 与 `secret_ref_id` |
| `secret_ref_id` | 已存密钥引用（AES-GCM 解密后使用） |
| `api_key` | 一次性 inline 密钥：不落库、不写日志、不回显；与 `secret_ref_id` 互斥 |
| `timeout_ms` | 1000~600000，缺省用 `FA_PROVIDER_DISCOVERY_TIMEOUT_MS`（默认 5000） |

响应：`{base_url, preset_id, auth_mode(none/inline/secret_ref/preset_secret_ref), models[{id,owned_by,created}], count, upstream_status}`。

### 4.2 错误分类（一律显式，不返回"连接失败"了事）

| 情形 | HTTP | 错误码 |
|---|---|---|
| 不可达 / DNS / 连接被拒 | 502 | `PROVIDER_DISCOVERY_NETWORK_ERROR` |
| 上游超时 | 504 | `PROVIDER_DISCOVERY_TIMEOUT` |
| 上游 401/403 | 400 | `PROVIDER_DISCOVERY_UNAUTHORIZED` |
| 上游 404 / 非 JSON / 缺 `data` / 无可用 id | 502 | `PROVIDER_DISCOVERY_INCOMPATIBLE` |
| 上游其它 4xx/5xx | 502 | `PROVIDER_DISCOVERY_UPSTREAM_ERROR` |
| 入参歧义 | 400 | `DISCOVERY_TARGET_REQUIRED` / `DISCOVERY_TARGET_CONFLICT` / `DISCOVERY_CREDENTIAL_CONFLICT` |

### 4.3 安全与治理

- 权限 **config_editor+**：`providers:write` 或 `configs:write` 任一（新增 `Principal.require_any`）；
  tester/viewer 403（用例覆盖）。
- 审计：成功/失败都写 `provider.preset.discover_models`，detail 只有
  `base_url` / `auth_mode` / `model_count` / `upstream_status` / `error_code` / `http_status`；
  **不含任何密钥材料**（用例断言明文密钥不出现在响应与审计里）。
  失败分支显式 `db.commit()`（请求以异常结束时依赖层会 rollback，否则失败审计会丢）。
- SSRF 收敛：仅 http(s)、拒绝 Base URL 内嵌 `user:pass@`（Provider 写入路径同步收紧）、
  不跟随上游重定向、响应体 1 MB 上限、模型条目 500 上限、连接数受限。
- 无密钥/1 字符密钥均可发现（不上游发 `Authorization` / 发 `Bearer k`）。

### 4.4 真实链路验证（真实 Console 进程 + 真实 Mock LLM 进程）

| 场景 | 期望 | 实测 |
|---|---|---|
| 无密钥发现 | 200 + 模型列表 | 200，`auth_mode=none`，`count=1` |
| inline 1 字符密钥 | 200（`Bearer k`） | 200，`auth_mode=inline` |
| 按 preset 发现 | 200（复用 base_url+secret） | 200，`auth_mode=none`（该 preset 无密钥） |
| 上游要求密钥 + 无密钥 | 400 `PROVIDER_DISCOVERY_UNAUTHORIZED` | 400，消息含 HTTP 401 |
| 上游要求密钥 + 1 字符密钥 | 200 + 2 个模型 | 200，`count=2` |
| 非兼容响应 | 502 `PROVIDER_DISCOVERY_INCOMPATIBLE` | 502 |
| 上游慢 + `timeout_ms=1000` | 504 `PROVIDER_DISCOVERY_TIMEOUT` | 504 |
| 未监听端口 | 502 `PROVIDER_DISCOVERY_NETWORK_ERROR` | 502 |

证据：`/opt/data/profiles/backend_dev/cache/scratch/evidence/after/evidence.json`、
`.../evidence/upstream/evidence.json`。

### 4.5 Mock LLM 扩展

`mocks/mock_llm.py` 的 `GET /v1/models` 支持：`MOCK_LLM_MODELS`（多模型）、
`MOCK_LLM_REQUIRE_KEY=1`（缺 `Authorization` → 401）、`MOCK_LLM_MODELS_SCENARIO`
/ `?scenario=` / `X-Mock-Scenario`（`error_401` / `error_500` / `incompatible` / `empty` / `timeout`）。

---

## 5. 契约刷新

`scripts/export_openapi.py` 同时导出：

- `/opt/data/projects/flash-agent/docs/contracts/openapi.json`（前端依赖，74 paths）
- `backend/flash-agent-backend/docs/contracts/openapi.json`（仓库副本，与上者 sha256 一致）

新增/变化：`POST /api/v1/provider-presets/discover-models`、
`ProviderDiscoverModelsRequest` / `ProviderModelsOut` / `DiscoveredModel`、
`ProviderPresetCreate.options` 的 9 个一等字段与范围、`SecretCreate/SecretRotate.value` 去掉 `minLength`。

---

## 6. 测试与回归

| 项 | 命令 | 结果 |
|---|---|---|
| 全量单测 | `.venv/bin/python -m pytest` | **335 passed**（基线 288，新增 47） |
| 本轮专项 | `pytest tests/test_test_feedback_round1.py tests/test_provider_discovery.py` | 23 + 24 全绿 |
| E2E 故事 | `.venv/bin/python -m tests.e2e.run_story` | `RESULT: PASS`（AT-001~013 全项，含重启/断连/越权/恢复） |
| 真实请求复验 | 本日志 §1.4 / §4.4 | 见证据文件 |

宿主机容器：本轮全部验证用本机 uvicorn 进程完成，**未启动任何 compose 容器**；
`docker ps` 只剩平台自带 `hermes01~03`，无 flash-agent 容器残留。

---

## 7. 提交（本地 commit，未 push）

| commit | 内容 |
|---|---|
| `6b6073a` | BUG-001 + CR-002：ProviderPreset 标准配置项升为一等字段，上下文窗口上限 1M |
| `6f1323a` | CR-001：密钥无最小长度限制，Provider 允许无密钥 |
| `03033e9` | CR-003：新增模型发现端点（PV-005 落地）+ Mock LLM `/v1/models` 扩展 |
| 本轮文档 commit | 修复日志 + OpenAPI 刷新 + 部署文档（02/07）同步 |

---

## 8. 遗留与观察（本轮不改，供后续决策）

1. **ProviderPreset 写权限与 UI 不一致（非本轮回归，既有问题）**：前端 Provider 页面按
   `configs:write` 判断可编辑，但后端 `POST/PATCH/DELETE /provider-presets` 要求
   **全局** `providers:write`，而 `config_editor` 角色没有该权限。即 config_editor 能看到
   编辑入口但保存会 403。本轮新增的模型发现端点已按"config_editor+"放行；若要同样放宽
   写权限，属于 RBAC 矩阵变更（需求 §3.1 六角色授权表），需人工确认后再动。
2. **`context_window_tokens=2048` 与 Runtime 预算**：Runtime `ContextBudget.for_window`
   对 <4096 的窗口按 4096 兜底（不报错，只是预算口径更大）。需求下限 2048 已放开，
   若要严格按 2048 计算预算，需同步调整 `runtime/context_budget.py`（本轮未动）。
3. **连接测试（test-connection）端点仍未实现**：前端 Provider 页"连接测试"按钮对应
   后端能力缺口（M-10，既有）。CR-003 的 `discover-models` 已可承担"填完 URL+密钥后
   验证连通并取模型列表"的主要用途；是否需要独立 test-connection 端点需产品确认。
4. **inline `api_key` 的请求体日志**：Console 未做请求体日志，故不会落盘；若后续引入
   请求审计中间件，必须对 `api_key` 字段做脱敏白名单。
