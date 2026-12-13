# D1 · 全仓 mock 422 存量清点表（32 处）+ 后端对应路由核对

- 分支 `v1.4/fa03-05-fe`，基线 `dab6bca` → 实现提交 `a652594`
- 后端事实源：`/opt/data/projects/flash-agent/backend/flash-agent-backend`（HEAD `ffdd00f`，**只读取证，未改后端**）
- 全局口径（逐条实跑）：
  - `console/api/errors.py:151-161`：`@app.exception_handler(RequestValidationError)` → **400 `VALIDATION_ERROR`**（全仓 pydantic 校验失败统一 400）
  - `grep -rEn "ApiError\([^)]*422" console/` → **0 命中**；`status_code=422` / `HTTPException(422)` / `HTTP_422` → **0 命中**
  - `console/api/openapi_contract.py`（MINOR-11）：导出契约把每个 operation 的 `422` 整块替换为 `400 + ErrorEnvelope`；权威契约 150 operation **0 处声明 422**
  - 后端 `ApiError` 状态码分布：404×123 / 400×113 / 409×55 / 401×20 / 403×10 / 503×4 / 500×2 / 504×1 / 502×1 / 413×1（**无 422**）
- 结论：**后端不存在任何返回 422 的路由** → 32 处 mock 422 全部为口径漂移，统一收敛 400（code 不变）。

| # | 文件:行（修复前） | mock 路由 | mock code | 后端对应实现（只读取证） | 后端状态 | 判定 |
|---|---|---|---|---|---|---|
| 1 | `admin.ts:64` | `POST /users` | `VALIDATION_ERROR` 用户名<3 | `schemas.py:94` `username: str = Field(min_length=3, max_length=64, pattern=…)` → pydantic → 全局 handler | **400** | 改 400 ✅ |
| 2 | `admin.ts:67` | `POST /users` | `VALIDATION_ERROR` 口令<8 | `schemas.py:95` `password: str = Field(min_length=12, …)` → pydantic → 全局 handler | **400** | 改 400 ✅（mock 阈值 8 宽于后端 12，既有近似，状态码口径已对齐） |
| 3 | `admin.ts:73` | `POST /users` | `VALIDATION_ERROR` 角色/作用域绑定 | `routes/users.py:69` `ApiError(400,"UNKNOWN_ROLE")`、`:76/:78` `ApiError(400,"INVALID_SCOPE")` | **400** | 改 400 ✅（code 为 mock 归并，既有近似） |
| 4 | `admin.ts:104` | `PATCH /users/:id` | `VALIDATION_ERROR` 状态不合法 | `schemas.py:104` `status: Literal["active","disabled","locked"] \| None` → pydantic → 全局 handler | **400** | 改 400 ✅ |
| 5 | `admin.ts:110` | `PATCH /users/:id` | `LAST_ADMIN` 不能停用最后一个系统管理员 | 后端**无该规则**（`routes/users.py:135-136` 仅 `ApiError(409,"SELF_DISABLE_FORBIDDEN")` 禁自禁）；全仓 `LAST_ADMIN` 0 命中 | 无 422 | 改 400 ✅（mock-only 更严规则；code 为 mock 专有，**遗留记录**，不越卡改行为） |
| 6 | `auth.ts:17` | `POST /auth/login` | `VALIDATION_ERROR` 用户名/口令 | `schemas.py:53-55` `LoginRequest`（username/password min_length=1）→ pydantic → 全局 handler | **400** | 改 400 ✅ |
| 7 | `config.ts:903` | `POST /runtimes/:id/config:publish` | `VALIDATION_ERROR` 请求体不是合法 JSON | FastAPI JSON 解析失败 → `RequestValidationError` → 全局 handler | **400** | 改 400 ✅ |
| 8 | `config.ts:1043` | `POST /runtimes/:id/config:rollback` | `VALIDATION_ERROR` 回滚必须填写原因 | `schemas.py:442-444` `reason: str = Field(default="", max_length=200)`（**无 min_length** → 后端不拒空串） | 无 422 | 改 400 ✅（mock 更严；后端无对应 422） |
| 9 | `confirmations.ts:21` | `POST /confirmations` | `VALIDATION_ERROR` action/target_type/target_id 必填 | `schemas.py:1408+` `ConfirmationCreate`（action Literal + 必填字段）→ pydantic → 全局 handler | **400** | 改 400 ✅ |
| 10 | `device.ts:53` | `POST /devices/rotate` | `VALIDATION_ERROR` 缺少 device_id | `schemas.py:292-294` `DeviceRotationRequest`（`device_type` + `device_credential` min_length=16）→ pydantic → 全局 handler | **400** | 改 400 ✅（mock 字段名与后端不同，既有近似，**遗留记录**） |
| 11 | `ops.ts:74` | `POST /runtimes/:id/operations` | `VALIDATION_ERROR` 操作必须填写原因 | `schemas.py:575-579` `OperationCreate.params: dict[str,Any]`（无 reason 必填）→ 后端不校验 | 无 422 | 改 400 ✅（mock 更严；**MINOR-2 可达分支**） |
| 12 | `ops.ts:77` | `POST /runtimes/:id/operations` | `IDEMPOTENCY_KEY_REQUIRED` | `routes/ops.py:146`、`:608` `ApiError(400,"IDEMPOTENCY_KEY_REQUIRED","写操作必须携带 Idempotency-Key")`（另 `test_cases.py:98`/`runner_policy.py:71`/`groups.py:31`/`config_m2.py:51`/`jobs.py:40` 同为 400） | **400** | 改 400 ✅（**MINOR-2 可达分支，实机逐条核对**） |
| 13 | `resources.ts:194` | `POST /profiles/:id/artifacts`（`validateArtifactCreate`） | `VALIDATION_ERROR` + `fields` | 后端 `ArtifactCreate` pydantic（kind Literal / path max 200 / body 1..262144）→ 全局 handler | **400** | 改 400 ✅ |
| 14 | `resources.ts:431` | `POST /nodes` | `VALIDATION_ERROR` Node 名称不能为空 | `schemas.py:154-156` `NodeCreate.name: str = Field(min_length=1, max_length=128)` → pydantic | **400** | 改 400 ✅ |
| 15 | `resources.ts:459` | `POST /nodes/:id/enrollment` | `VALIDATION_ERROR` + `fields[query.ttl_seconds]` | `routes/fleet.py:1361` `ttl_seconds: int = Query(3600, ge=60, le=86400)` → `RequestValidationError` | **400** | 改 400 ✅ |
| 16 | `resources.ts:571` | `POST /runtimes` | `VALIDATION_ERROR` 必须选择有效 Node | `routes/fleet.py:697` `ApiError(400,"NODE_NOT_FOUND","指定的 Node 不存在")` | **400** | 改 400 ✅ |
| 17 | `resources.ts:577` | `POST /runtimes` | `VALIDATION_ERROR`（`validateRuntimeName`） | 后端 RuntimeCreate pydantic + 名称校验（重名走 `fleet.py:699` 409） | **400** | 改 400 ✅ |
| 18 | `resources.ts:776` | `POST /runtimes/:id/enrollment` | `VALIDATION_ERROR` + `fields[query.ttl_seconds]` | `routes/fleet.py:1426` `ttl_seconds: int = Query(3600, ge=60, le=86400)` → `RequestValidationError` | **400** | 改 400 ✅ |
| 19 | `resources.ts:850` | `PUT /runtimes/:id/tags` | `VALIDATION_ERROR` list_type | `schemas.py:204-207` `RuntimeTagsUpdate.tags: list[str] = Field(default_factory=list, max_length=20)` → pydantic | **400** | 改 400 ✅ |
| 20 | `resources.ts:855` | `PUT /runtimes/:id/tags` | `VALIDATION_ERROR` too_long（>20） | 同上（`max_length=20`）→ pydantic | **400** | 改 400 ✅ |
| 21 | `resources.ts:860` | `PUT /runtimes/:id/tags` | `VALIDATION_ERROR` string_type | 同上（`list[str]`）→ pydantic | **400** | 改 400 ✅ |
| 22 | `resources.ts:906` | `POST /runtime-groups` | `VALIDATION_ERROR` 分组名称不能为空 | `schemas.py:1336-1338` `RuntimeGroupCreate.name: str = Field(min_length=1, …)` → pydantic | **400** | 改 400 ✅ |
| 23 | `resources.ts:1102` | `POST /provider-presets` | `VALIDATION_ERROR` 表单校验失败 | 后端 ProviderPreset pydantic + service 校验（`routes/resources.py` 系列 `ApiError(400, …)`） | **400** | 改 400 ✅ |
| 24 | `resources.ts:1250` | `PATCH /provider-presets/:id` | `VALIDATION_ERROR` 表单校验失败 | 同上 | **400** | 改 400 ✅ |
| 25 | `resources.ts:1288` | `POST /profiles` | `VALIDATION_ERROR` 名称与 slug 不能为空 | `schemas.py:813-816` `ProfileCreate.name min_length=1 / slug min_length=2` → pydantic | **400** | 改 400 ✅ |
| 26 | `resources.ts:1290` | `POST /profiles` | `VALIDATION_ERROR` slug 字符集 | 同上（slug 约束）+ 服务层校验 | **400** | 改 400 ✅ |
| 27 | `resources.ts:1440` | `POST /mcp-servers` | `VALIDATION_ERROR` 表单校验失败 | 后端 McpServer pydantic + service 校验（400 族） | **400** | 改 400 ✅ |
| 28 | `resources.ts:1510` | `PATCH /mcp-servers/:id` | `VALIDATION_ERROR` 表单校验失败 | 同上 | **400** | 改 400 ✅ |
| 29 | `resources.ts:1512` | `PATCH /mcp-servers/:id` | `VALIDATION_ERROR`（`validateAllowedTools`） | 同上（工具白名单校验 400 族） | **400** | 改 400 ✅ |
| 30 | `resources.ts:1874` | `POST /secrets` | `VALIDATION_ERROR` 名称/值 | 后端 SecretCreate pydantic + `_validate_value`（400 族） | **400** | 改 400 ✅ |
| 31 | `resources.ts:1909` | `POST /secrets/:id/rotate` | `VALIDATION_ERROR`（`validateSecretValue`） | `services/secret_service.py:91-96` `rotate_secret` → `_validate_value` 400 族（密钥不存在为 404） | **400** | 改 400 ✅ |
| 32 | `resources.ts:1999` | `POST /secret-bindings` | `VALIDATION_ERROR` Secret 不存在 | `services/secret_service.py:259-263` `bind_secret` → **`ApiError(404,"SECRET_NOT_FOUND","密钥不存在")`** | **404**（非 422） | 改 400 ✅（按卡统一收敛；**状态/code 与后端 404 不一致为既有 mock 近似，遗留记录**，本卡不改行为） |

## 汇总

- **32 处全部改 400**（`fail(422, …)` → `fail(400, …)`，`code`/文案/`details` 逐字保留，零逻辑删除）。
- **无「真实 422 路由」需保留**：后端全仓无任何 422 返回路径（`ApiError(422)`=0、`status_code=422`=0、全局 `RequestValidationError`→400）。
- **两条与后端不一致的既有 mock 近似（如实记录，未越卡修改）**：
  1. `admin.ts:110` `LAST_ADMIN`（后端无此规则，仅 409 `SELF_DISABLE_FORBIDDEN`）；
  2. `resources.ts:1999` `POST /secret-bindings` Secret 不存在（后端 404 `SECRET_NOT_FOUND`，mock 归 400 `VALIDATION_ERROR`）；
  另有 `device.ts:53` mock 请求字段（`device_id`）与后端 `DeviceRotationRequest`（`device_type`/`device_credential`）不同名——均为**既有存量**，非本卡引入，按纪律不扩大范围。
- 同步更新断言 2 处：`tests/runtimeTags.test.ts:150-161`（21 个标签 / 非数组 → 400）、`tests/tokenUnitsGolden.test.ts:260-275`（非法单位 → 400）。
