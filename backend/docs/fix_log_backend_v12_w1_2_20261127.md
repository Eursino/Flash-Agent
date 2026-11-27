# v1.2 W1-2 工程日志：F2 工具注册与风险级 + 写工具 + 预算/DryRun

- **卡片**：`t_3d0db955`（[v1.2][W1-2] F2 工具注册风险级+写工具+预算DryRun）
- **分支**：`v1.2/w1-1-http-tool`（W1-2 叠加在 W1-1 之上；本卡不新建分支、不 push、不动 main）
- **基线**：`8582e81`（W1-1 证据包 HEAD，其代码提交为 `b403321`）
- **本卡提交**：`1a7deb2`（代码 + 用例）；证据包为后续提交
- **范围边界**：配置 Schema/能力门控在 W1-3、`TOOL_AUDIT` 审计在 W1-4 —— 本卡只做
  「注册与风险级、写工具、门控、预算、DryRun 语义」，不改配置 Schema、不新增审计事件。
- 日期：2026-11-27

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `runtime/http_tool.py` | 新增 `http_request_write`（写方法，`privileged`）、`WRITE_PARAMETERS`、门控谓词、`HttpCallBudget`（每次 run 预算 + 并发闸门）、`build_http_tools()`；`execute_http_request()` 支持 `methods`/`default_method`/`allow_body`（读路径行为不变） |
| `runtime/http_policy.py` | 新增 `WRITE_METHODS`（与 `READ_ONLY_METHODS` 不相交）、`ALL_METHODS`、`DEFAULT_WRITE_METHOD`、`MAX_REQUEST_BODY_BYTES=65536` |
| `runtime/service.py` | `_local_tools(config)` 装配两个 HTTP 工具（**每次 run 新建一份工具集 = 预算重置**），按 `is_enabled` 过滤未开启项 |
| `tests/test_v12_w12_http_write_budget.py` | 39 例证伪用例（schema 同构 / ToolSpec 契约 / 可见性矩阵 / 写工具真实出网与 SSRF 0 连接 / body 校验 / 重定向 / 预算上限与并发 / `/v1/execute` 端到端：未开 `allow_write` 不下发、写审批挂起、DryRun 写 mock 读真跑） |

## 2. 关键设计决定（与设计包对齐的理由）

### 2.1 读写拆两个工具（D2）

`ToolSpec.risk_level` 与 `ToolApprovalPolicy` 都是**按工具名**判定的（`runtime/approvals.py`），
参数级动态风险会引入第二套口径。拆成两个工具后：

- `http_request`：`read_only=True`、`risk_level=read_only`、方法 `GET/HEAD`；
- `http_request_write`：`read_only=False`、`risk_level=privileged`、方法
  `POST/PUT/PATCH/DELETE/OPTIONS`（设计 §4.1 明确包含 OPTIONS）。

两个工具**共用同一份** `http_policy` guard（SSRF 拦截表 / DNS 固定 / 逐跳复检 / 截断 /
脱敏），写工具没有第二条放行通路 —— 用例 `test_write_tool_reuses_ssrf_guard_and_never_connects`
以「0 连接」为断言口径，而不是「返回了某个 error_code」。

### 2.2 写工具三重闸门

设计 §6：`tools.http_request.enabled`（默认 false）+ `tools.http_request.allow_write`
（默认 false）+ 既有环境开关 `FA_ALLOW_WRITE_TOOLS`。落地方式：

- **配置两重**由 `LocalTool.enabled_for` 谓词承担（`http_request_enabled` /
  `http_write_tool_enabled`）。严格布尔：字符串 `"true"`、数字 `1` 都不算开启
  （配置写错 ≠ 意外开网），用例见 `test_tool_visibility_matrix`。
- **环境一重**由既有 `/v1/execute` 的 `write_enabled` 承担
  （`write_tools_allowed() or payload.write_enabled or payload.dry_run`），不重复实现。
  DryRun 是设计里明确的例外：写工具进 Schema 供模型「计划写入」，执行端由
  `DryRunToolExecutor` mock。
- 未开启的工具**既不下发 Schema、也不进执行器**：两者用同一份 `is_enabled(config)`
  判定（`_local_tools` 的过滤结果同时喂 `builtin_specs` 与 `LocalToolExecutor`）。

### 2.3 预算（mode ceiling）与并发

- `HttpCallBudget` 是**一次 run** 的计数：`runtime/service.py` 在每个请求里新建内置
  工具集（`_local_tools(config)`），预算随工具实例创建/丢弃，等价于「按
  `session_key + run_id` 重置」；`reset()` 供宿主显式复用实例时清零。
- `max_requests_per_run` 默认 **8**，与 `MODE_LIMITS["complex"]["max_tool_rounds"]`
  对齐（用例 `test_max_requests_per_run_matches_mode_ceiling` 固化这条不变量），
  配置可收紧（`test_budget_limit_comes_from_effective_config`）。
- 并发上限 **2**（`asyncio.Semaphore`，同批次内）：`test_budget_caps_concurrent_outbound_requests`
  实测 4 个并发调用在飞峰值 = 2。
- 超预算 → `HTTP_BUDGET_EXCEEDED`，且 **0 出网**（用例断言 transport 只收到 2 个请求）。
- 读写共享同一份预算：不允许「换工具翻倍额度」。

### 2.4 写方法的重定向语义

`follow_redirects=False` + 手动循环不变；新增 `_redirect_followup`：

- 301/302/303 且方法非 GET/HEAD → 降级 GET 并丢 body（303 是标准语义，301/302 是
  requests/httpx 的既成事实）；
- 307/308 → 保留方法与 body（RFC 7231 要求）;
- 跨 origin 仍剥离 `Authorization`/`Cookie` 等凭据头，每跳重跑 guard。

## 3. 证伪证据（`docs/evidence/v12_w1_2/`）

| 证据 | 结果 |
|---|---|
| `new_tests_green.log` | 39 passed（本卡新用例全绿） |
| `baseline_absent.log` | 基线 `8582e81` 原样拷入用例 → `ImportError: cannot import name 'ALLOW_WRITE_CONFIG_KEY'`（1 collection error） |
| `mut1_risk.log` | 写工具风险级降成只读 → **2 failed**（ToolSpec 契约、审批挂起） |
| `mut2_gate.log` | 去掉 `allow_write` 门控 → **6 failed**（可见性矩阵 4 例 + 未开不下发 2 例） |
| `mut3_budget.log` | 预算占号永远成功 → **4 failed**（上限/共享/配置收紧/重置） |
| `mut4_body.log` | 写工具不发 body → **3 failed**（POST body、307 保留 body、303 丢 body） |
| `mut5_redirect.log` | 重定向不降级方法 → **1 failed**（303 → GET） |
| `contract_sec005.log` | `test_openapi_contract_sync` + `test_sec005_audit_before_after` + `test_minor11_openapi_alignment`：8 passed / 2 skipped（本卡未改路由、未加 `record_audit` 调用点，契约无需重导） |
| `pg_matrix.log` + `postgres_matrix.xml` | PG 全量 **1796 例 / 0 failed / 0 errors / 9 skipped**（951.81s）；基线 1582 → W1-1 1757 → 本卡 1796（+39，无丢例） |
| `leak_check.log` | 凭据扫描 `verdict=NONE` |

## 4. 与相邻卡片的关系（未越界）

- **W1-3（配置 Schema + 能力门控）**：`tools.http_request` 尚未进 `RUNTIME_CONFIG_SCHEMA`
  （`additionalProperties: false` 会拒绝该键），因此服务级用例把段直接注入**生效配置**
  （`effective_config` 是 Runtime 读取配置的唯一入口），不骗过 Schema 校验。
  W1-3 落 Schema 后本卡用例的注入即等价于真实配置路径；`Runtime.capabilities` 里的
  `http_tool` 也未加（设计 §7 归属 W1-3）。
- **W1-4（审计）**：未新增 `TOOL_AUDIT`、未新增 `record_audit` 调用点（SEC-005 门禁仍绿）。
- **前端**：零改动。
- **W1-1**：`PinnedIPTransport` / guard / 截断 / 脱敏全部原样复用，W1-1 的 175 例仍全绿
  （本地与 PG 矩阵均已复跑）。

## 5. 已知限制 / 后续建议

1. 预算「占号即计数」：排队过久被取消的调用也算一次尝试（否则慢服务可用排队绕过上限）。
2. 写工具在**通道路径**仍遵循既有口径：`write_enabled=write_approval_required` 时写工具
   可进 Schema，但 privileged 审批每次调用挂起（与 `local_exec` 同一语义）。若产品要求
   「通道也必须 `FA_ALLOW_WRITE_TOOLS`」，属 W1-3 的策略问题，本卡不擅自改既有契约。
3. 写工具 `body` 只接受字符串（JSON 由模型序列化）；不提供 multipart/文件上传（设计
   §1.2 非目标）。
4. `/v1/compare` 的两个引擎共用**同一份执行环境**（工具实例只有一套），因此也共用一份
   出网预算：总量仍被 `max_requests_per_run` 卡住（只会更保守，不会越权），但两个引擎
   之间可能出现「先跑的把额度用完」的差异。v1.2 未把 HTTP 工具列为 compare 的一等
   对比面（compare 默认 dry_run=true，写工具在 mock 层就被拦），建议在 W4 集成时按
   「每个引擎一份预算」重排 `compare_engines`（需要把预算句柄随 `RunRequest` 传下去）。
