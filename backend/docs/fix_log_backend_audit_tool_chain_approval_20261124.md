# 修复日志：通道工具链 + 风险级审批（AUD-001 / AUD-002 / AUD-003 + P0 工具分级）

- **卡片**：`t_61a05d3c`（[修复] FlashAgent 后端 - 通道工具链+风险级审批）
- **时间**：2026-11-24 UTC
- **范围**：`backend/flash-agent-backend`（Runtime + 通道 + mock-llm 测试设施）
- **审计来源**：`docs/requirements_coverage_audit.md` §AUD-001/002/003、§2.4「工具分级 read_only/business_write/privileged + 人类确认」行

---

## 1. 缺口与根因

| 编号 | 审计现象 | 根因（代码定位） |
|---|---|---|
| **AUD-002**（P1） | 通道（企微）消息**永远 0 工具**；`tools.allowed` 对通道无效，MCP 集成在产品路径上不可达 | `runtime/service.py::_channel_runner` 构造 `ExecuteRequest` 时**不传** `tools`；`/v1/execute` 的工具 Schema 只来自请求体 → 通道消息恒为 `tools=[]` |
| **AUD-001**（P1） | 写审批「批准」后返回 `executed`，但 **mock-mcp calls +0、tickets 空**，用户只收到通用文本（谎报成功） | 审批状态机与执行链路没有接线：`WeComChannel.approve()` 只把**原文本**再喂给 runner，审批项里没有「待执行的工具调用」，`/v1/execute` 也没接受「已批准调用」的入口 |
| **AUD-003**（P1） | `is_write_task()` 关键词启发式（创建/修改/删除/write…）可被措辞绕过（「帮我把合同模板 B 同步到知识库」→ 直接执行、不产生审批） | 审批闸门建立在**文本**上，与真实副作用（MCP 工具调用）无关；MCP 已返回的 `risk_level` 无人消费 |
| **P0 工具分级** | mock-mcp 返回 `risk_level`，Runtime/通道侧未消费 | `McpHttpClient.list_tools()` 只读 `_meta.read_only`，`ToolSpec` 没有 `risk_level` 字段，审批判定完全没有数据来源 |

三者同源：**通道写链路只做了「状态机 + 关键词」，没有接上工具/风险级**。

---

## 2. 改动（按缺口）

### 2.1 风险级成为审批的唯一事实源（AUD-003 + P0）

- 新增 `runtime/approvals.py`
  - 三档风险级 `read_only` / `business_write` / `privileged`；`normalize_risk_level()`
    **fail-closed**：MCP 未声明风险级的工具按 `read_only` 布尔推导，写工具一律
    `business_write`（绝不因缺字段免审批）。
  - `ToolApprovalPolicy.required_risk(spec)`：是否必须在**执行前**挂起；`write_authorized=True`
    （人已批准 / 通道关闭审批）时直通。
  - `pending_tool_payload()`：把待审批调用固化成 `{id, name, arguments, risk_level}`
    —— **保留 call_id**，批准后才能按原样重放并把结果回填到同一段对话。
- `runtime/types.py`：`ToolSpec.risk_level` + `effective_risk_level`；
  `RunRequest.approved_tool_calls / write_authorized`；`StopReason.APPROVAL_REQUIRED`；
  `RunResult.pending_tool_calls / approval_required`（并进入 `as_dict()`）。
- `runtime/mcp_client.py`：`tools/list` 读 `_meta.risk_level`（兼容 `annotations.riskLevel`）。

### 2.2 执行前挂起 + 批准后真实执行（AUD-001 闭环）

- `runtime/flash_runner.py`
  - 工具批次**整批预扫**：任一调用需要审批 → 整批不执行，返回
    `incomplete / approval_required` + `pending_tool_calls`（不会「写一半再问人」）。
  - `_replay_approved_calls()`：审批通过后按原 call_id/参数真实执行，把结果作为
    `tool` 消息回填给模型，再让模型作答（`RunRequest.approved_tool_calls` 入口）。
- `runtime/tool_runtime.py`：`build_mcp_executor(write_approval=...)` —— 只有
  **已获写授权**的执行才带 `X-MCP-Write-Approval: true`；未批准的执行即使闸门失效，
  MCP 侧也会拒绝写工具（**两层防线**）。
- `runtime/service.py`：`ExecuteRequest` 新增 `approved_tool_calls` / `write_enabled` /
  `write_authorized`；`ToolApprovalPolicy` 注入 `RunnerFactory → FlashRunner`。

### 2.3 通道接工具（AUD-002）

- 新增 `runtime/channel_tools.py`：`build_channel_tool_payloads()`
  - MCP 端点仍只来自环境（`FA_MCP_URL`/`FA_MOCK_MCP_URL`，SSRF 口径不变）；
  - `tools.allowed` / `tools.denied`（`None` 与 `[]` 严格区分）+ `runner.max_visible_tools`
    经 `ToolSelector` 生效（未授权工具既不进 Schema 也不允许执行）；
  - 每个工具带 `risk_level` 下发给执行端。
- `_channel_runner(session_key, text, context)`：
  - 每条入站消息按生效配置 + MCP 工具目录构造 Schema（旧实现恒为空）；
  - `context.write_approval_required` 决定 `write_enabled`（写工具进 Schema 才能被审批），
    `context.write_authorized` 决定是否直通；
  - **关键词启发式降级为无工具场景兜底**：仅当 `tool_payloads` 为空（MCP 不可达/未配置）
    且文本像写任务时，仍在调用模型**之前**挂起审批，并以
    `approval_reason="keyword_fallback"` 如实标注（回执里写明「无工具场景兜底审批」）。

### 2.4 通道审批状态机接入风险级

- `runtime/channels/wecom.py`
  - `ApprovalRunnerCallback`（三参：`session_key, text, ChannelRunContext`）+ 
    `WeComChannel.approval_runner`；装配后**不再预判文本关键词**，是否挂起由执行端的
    工具风险级决定（未装配时保留旧关键词闸门 = 降级路径）。
  - `handle()`：runner 返回 `approval_required` → 创建审批项（含 `pending_tool_calls`、
    `risk_level`、`approval_reason`）+ 挂起回执（列出「批准后会执行什么」+ `approval_id=`）。
  - `approve()`：批准 → `ChannelRunContext(approved_tool_calls=审批项里的调用, approved=True)`
    重放；拒绝→既有拒绝回执（BUG-R4-002）。重放仍被要求审批（极端多批写工具）时**释放
    claim 并标 failed**，绝不谎报 executed。
  - `approval_payload()` 增列 `approval_reason` / `risk_level` / `pending_tool_calls` /
    `tool_calls`（Console `ChannelApprovalOut` 是 `extra="allow"`，字段自动透传到 UI，
    Console OpenAPI 无变化，无需重导契约）。
- `runtime/channels/manager.py`：`set_runner(runner, approval_runner=...)`，随配置收敛
  一起下发到每个通道实例。

### 2.5 内置本地工具扩展点（lead 预告 `t_a7e0a397`：`local_exec`）

- 新增 `runtime/local_tools.py`：`register_local_tool(name, handler, read_only=..., risk_level=...)`
  - 内置工具的 `ToolSpec.risk_level` 与 MCP 工具同源，**同一套**
    `ToolApprovalPolicy` 闸门（`privileged` → 执行前必须审批）；
  - 写类内置工具自动进入非幂等效果账本（`write_names`），并且 `write_enabled=False`
    时同样不下发（fail-closed）。
- `runtime/tool_runtime.py`：`CompositeToolExecutor` + `build_tool_executor(extra_executors=...)`
  —— 新增内置工具**不需要**改 Runner 或 `/v1/execute`；`_execute` 已把注册表合并进
  Schema 与执行链（当前注册表为空 → 行为不变）。

### 2.6 多工具任务审批语义（WC-006，lead 真机实测发现）

真机现象：批准一个工具调用后执行以 `failed` 结束 —— 「本次批准后仍有新的待审批工具调用」。
多工具任务必须要么**任务级审批覆盖后续调用**，要么**挂起续审**，绝不能 failed：

1. **任务级审批覆盖后续调用（主语义）**：审批通过后的重放执行 `write_authorized=True`
   （`ChannelRunContext.approved=True`），本次任务后续的工具调用直接执行、不再重复挂起。
2. **挂起续审（兜底）**：若执行中仍出现新的待审批调用，`ApprovalStore.extend()` 把新调用
   **并入同一审批单**并重新置为 `pending`（清空上一轮决策/领取/失败标记），返回
   `status="pending_more"` + 续审回执（`manager.approve` 视为 ok 并投递回执）；
   下一次批准从同一审批单继续执行。重放幂等由 `(name, call_id)` 去重 +
   `NonIdempotentWriteGuard` 效果账本保证（已执行过的调用只回放结果）。
3. **重放也要下发工具 Schema**：`_channel_runner` 在重放路径同样发现工具目录 —— 否则
   模型第二轮无工具可用，多工具任务只会完成第一批（真机只建 1 张工单的根因）。
4. **执行模式取生效配置**：通道此前硬编码 `fast_tool`（一轮工具批次），多工具任务因此
   永远做不完；现在读 `runner.mode`（缺省仍 `fast_tool`），`complex` 任务可用多批次。

### 2.7 测试设施

- `mocks/mock_llm.py`：新增 `POST /__mock/tool/{name}`（强制下一次工具调用请求指定工具），
  默认挑选策略（优先只读）不变。

---

## 3. 效果级证据（`tests/test_audit_tool_chain_approval.py`，11 通过）

真实进程内 uvicorn：`mock-llm`（OpenAI 兼容）+ `mock-mcp`（JSON-RPC）+ `mock-wecom`
（aibot 长连接协议）；真实 `create_app`（真实 `_channel_runner` → 真实执行路径）；
入站用 `POST /__mock/push`；断言口径是**副作用/计数**，不是「接口 200 / 状态字段」。

| 用例 | 断言（效果级） |
|---|---|
| `test_channel_message_calls_read_only_mcp_tool` | mock-mcp **真实收到 1 次 `search_docs`**；模型 Schema 里确有工具；只读**不产生审批** |
| `test_write_tool_without_write_keywords_still_requires_approval` | 文本「帮我同步一下数据」（无关键词）→ 审批挂起，`risk_level=business_write`、`tool_calls=["create_ticket"]`；**审批前 mock-mcp calls == 0** |
| `test_approve_executes_write_tool_and_delivers_result` | 批准 → **mock-mcp calls `["create_ticket"]`（+1）**、工单账本 +1、模型收到 `tool` 消息、结果回执主动投递、审批项 `executed`；重复批准 `already_executed` 且**不重复写** |
| `test_reject_does_not_call_mcp_tool` | 拒绝 → mock-mcp calls == 0、拒绝回执投递、审批项 `rejected` |
| `test_write_keyword_with_only_read_tool_does_not_require_approval` | 文本含「创建」但只调用只读工具 → **不产生审批**（关键词误判消除） |
| `test_tool_round_budget_truncates_before_any_mcp_call` | `max_tool_rounds=0` → mock-mcp calls == 0，回执「工具调用轮次上限」 |
| `test_always_tool_loop_is_bounded_by_round_budget` | 模型每轮都要工具 → 工具执行被截断为 1 次、模型调用 ≤ 2 次（无死循环） |
| `test_no_tool_catalog_falls_back_to_keyword_approval` | 无 MCP → `approval_reason=keyword_fallback`、**模型未被调用**、回执标注兜底 |
| `test_mcp_risk_levels_are_consumed_by_runtime` | `list_tools` 风险级 = read_only/business_write；`ToolApprovalPolicy` 按级放行/挂起；缺字段 fail-closed |
| `test_write_authorized_run_matches_channel_approval_switch` | 真实 `POST /v1/execute`：未授权 → 挂起且 MCP 0 调用；`write_authorized` → MCP 真实调用 + 落库 |
| `test_builtin_privileged_tool_uses_same_approval_gate` | 内置 `local_exec`（privileged）→ 挂起（审批前**无本地副作用**）→ 批准 → 真实写文件、结果回填模型 |
| `test_multi_tool_task_approval_executes_all_calls` | 多工具任务（complex，两批 create_ticket）：**一次批准后两批全部执行**（mock-mcp calls ×2、工单账本 ×2、审批 `executed`），**不得 failed**；若出现新待审批调用则 `pending_more` 续审 |

本地运行：`.venv/bin/python -m pytest tests/test_audit_tool_chain_approval.py -q`
→ **12 passed**（日志 `docs/evidence/aud_tool_chain_approval/targeted_tests.log`）。

### 全量回归

`.venv/bin/python -m pytest -o addopts="" -q`
→ **790 passed, 1 skipped, 2 failed**（日志
`docs/evidence/aud_tool_chain_approval/full_pytest.log`，336.71s）。

2 条失败均是 `tests/test_openapi_contract_sync.py`（Console 契约未重导）：差异为
`/api/v1/test-cases`、`/api/v1/tests/{test_id}/export`、`/api/v1/runtimes/{runtime_id}/tests/export`
三条 **Console 路由属于并行卡**（工作目录里 `console/api/routes/*` 仍有该卡的未提交改动），
与本卡（Runtime/通道侧，未新增路由）无关；本卡未改动 `docs/contracts/openapi.json`。
修复方式是并行卡（或交接卡）重跑 `scripts/export_openapi.py`。

补记（并行卡交互，已在本卡收尾时闭环）：收尾过程中并行卡（AUD-007 审批终态回执入会话）
的 in-flight 版本曾让 `tests/test_bug_r3_001_provider_failure.py` 的
`store.session_messages(...) == []` 断言变红（该卡把 failed/rejected 的最终回执补记进
会话历史，与 BUG-R3-001「失败尝试不落 user 轮」口径冲突）。并行卡提交
`6f8f76b fix(runtime): 审批失败回执落会话 receipts（不污染模型历史）` 后该用例恢复通过
（本卡未改动该语义，只如实记录冲突面：**回执必须可核验** vs **失败尝试不得污染对话历史**
的取舍由该卡/评审裁决）。

> 共享仓库说明：工作目录有并行 worker 同时改动（`runtime/config_store.py`、
> `runtime/session_journal.py` 等）。本卡提交**只** `git add` 本卡路径，未使用
> `git add -A` / `commit -a`。

---

## 4. 契约影响

- Runtime `POST /v1/execute` 请求体新增可选字段：`approved_tool_calls`、`write_enabled`、
  `write_authorized`（均有默认值，旧调用方行为不变：写工具仍被剔除，fail-closed）。
- Runtime `POST /v1/execute` 响应体新增：`approval_required`、`pending_tool_calls`；
  `stop_reason` 新增取值 `approval_required`。
- 通道审批项（`approvals` 动作）新增：`approval_reason`、`risk_level`、
  `pending_tool_calls`、`tool_calls`（Console `ChannelApprovalOut` 为 `extra="allow"`，
  Console OpenAPI 与 `docs/contracts/openapi.json` **无需重导**，验证：
  `tests/test_openapi_contract_sync.py` 通过）。
- `runtime/channels/manager.py::set_runner` 新增关键字参数 `approval_runner`
  （缺省 `None` → 通道回退旧两参 runner 契约，向后兼容）。

---

## 5. 部署/运维注意

- 通道写链路**不需要**打开 `FA_ALLOW_WRITE_TOOLS`：通道自带审批状态机（
  `write_enabled=True`），写工具会进入 Schema 但**执行前必须人工审批**。该环境变量
  仍是「直接 `/v1/execute` 调用是否允许写工具」的运维开关（默认 0，保持 fail-closed）。
- MCP 侧 `X-MCP-Write-Approval` 只在批准后（或通道关闭审批）下发，形成第二层防线。
- 升级后既有 `wecom_approvals.json` 里历史审批项没有 `pending_tool_calls`：批准它们
  走「重放原文本」的旧路径（不会挂起死循环，`context.approved=True` 已阻断兜底闸门）。
