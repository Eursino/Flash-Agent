# 修复日志：审批安全语义 B1 + 2 MAJOR（通道工具链审查 r1）

- **卡**：`t_fddd94d8`（[修复] FlashAgent 后端 - 审批安全语义B1+2M）
- **审查报告**：`docs/code_review_report_channel_tools_r1.md`（approved=false，1 BLOCKER / 2 MAJOR / 7 MINOR，security_issues=3）
- **工作目录**：`backend/flash-agent-backend`
- **基线**：`f39a4a3`（隔离 worktree `/opt/data/profiles/backend_dev/cache/scratch/wt-t_fddd94d8`）
- **接力（收尾卡 `t_d9880af5`）**：patch 三方应用到 `main` `fb78fb8` 的干净 worktree
  `wt-t_d9880af5`（10 个跟踪文件全部 applied cleanly，无冲突），基线对照 worktree
  `wt-t_d9880af5-base`（同一 `main`，不打 patch）；全量与基线数字见 §5。
- **本轮范围**：BLOCKER-1、MAJOR-1、MAJOR-2、MINOR-1（安全）。其余 MINOR（2/3/4/5/6/7）不在本卡。

## 1. BLOCKER-1：风险分级 fail-open → fail-closed（未知 = 最高风险）

**根因**：`runtime/mcp_client.py` 在 `_meta.read_only` 与 `annotations.readOnlyHint`
**都缺失**时按 `read_only=True` 兜底 → `normalize_risk_level(None, read_only=True)` 返回
`read_only` → 工具进 Schema、免审批、也不带 `X-MCP-Write-Approval`（审查 P18：无元数据的
`purge_records` 被一句话直接执行）。

**修复**：

- `runtime/approvals.py` 新增 `resolve_declared_risk(*, risk_value, read_only)`：
  - 显式 `risk_level`/`annotations.riskLevel` → 原样归一；
  - 只声明 `read_only`/`readOnlyHint` → 只读 / `business_write`；
  - **完全没有风险元数据（`read_only is None`）→ `privileged`（最高风险）**，一律走审批。
- `runtime/mcp_client.py::list_tools`：`read_only` 只在**显式声明 true** 时为 True；
  其余情况按 `resolve_declared_risk` 判级（未声明 → `privileged`）。

**效果**：`tests/test_approval_security_semantics.py`
- `test_unannotated_mcp_tool_is_privileged`：自建**无任何元数据**的最小 MCP 服务端 →
  `read_only is False`、`effective_risk_level == "privileged"`；
- `test_unannotated_destructive_tool_suspends_and_never_executes`：真实企微入站 →
  挂起（`pending`，风险级 privileged）且最小 MCP **0 调用**；批准后恰好执行 1 次。

## 2. MAJOR-1：审批范围 = 审批单明确列出的调用（不再覆盖整个任务）

**根因**：`ChannelRunContext.write_authorized` 在「人已批准」时短路成 True
（`approved or not write_approval_required or bool(approved_tool_calls)`），重放时
`ToolApprovalPolicy(write_authorized=True)` 对整个任务的所有写调用免审 → 批准
`create_ticket` 后未列出的 `delete_ticket` / `privileged` 内置工具都被执行（P06/P06c）。

**修复**：

- `ToolApprovalPolicy` 新增 `authorized_calls`（"审批单范围"）：`required_risk(spec, call)`
  只在调用命中范围（**工具名 + call_id + 参数指纹**，`call_fingerprint`）时直通；范围外
  的写调用一律返回风险级 → 重新挂起。`write_authorized` 现在**只**表示"整体免审批"
  （通道显式关闭审批 / Dry Run）。两者同时存在时 scope 优先（更严格）。
- `ChannelRunContext.write_authorized` 收窄为「仅通道关闭审批」；新增 `approval_credential`。
  重放时 `payload.write_authorized` 仍为 True（驱动 MCP 写审批头这一层防线），但审批
  范围由 policy 收窄。
- `runtime/service.py::_prepare`：`ToolApprovalPolicy(write_authorized=<仅整体授权>,
  authorized_calls=approved_tool_calls)`。
- `runtime/flash_runner.py::_pending_approvals`：把本次 `ToolCall` 一并传给策略做范围判定。
- `wecom.ApprovalStore.extend()`：续审时**待执行范围只保留新一批**（旧批已执行，合并重放
  会重复执行且让"将执行什么"与事实不符）；已执行调用累积到 `executed_tool_calls`；
  `mark_executed` 与执行回执都带上 `executed_tool_calls`，回执文案追加"本次执行工具：…"，
  挂起回执在工具行标注"仅限此调用"。
- `ChannelRunResult` 新增 `executed_tool_calls`（来自 `/v1/execute` 的 `tool_results`）。

**效果**：`test_approved_scope_does_not_cover_unlisted_tool`（mock-llm 新场景
`tool_escalate`）：批准 `create_ticket` 后模型改调 `delete_ticket` →
① 第一次批准返回 `pending_more`（不是 failed/executed）；② 此时 MCP 只有
`create_ticket`、预置工单 `T-000001` 仍在（**删除未发生**）；③ 审批单
`pending_tool_calls` 只剩 `delete_ticket`、`executed_tool_calls` 记录
`create_ticket`；④ 回执明示范围；⑤ 同一审批单再次批准 → `executed`，两批都真实执行、
工单被删，`executed_tool_calls` 两个调用都在案。
`test_multi_tool_task_approval_executes_all_calls` 同步改为**逐批审批**语义
（旧口径"批准一次覆盖整任务"正是 MAJOR-1 的缺陷），仍保证「绝不 failed、两批都落库」。

## 3. MAJOR-2：审批挂起 ≠ 执行失败（不再触发 N-11 配置回退）

**根因**：`service._execute` 对 `RunResult.succeeded`（`INCOMPLETE/approval_required`
为 False）统一 `note_execution_result(success=False)` → 3 次挂起达到阈值即
`mark_unhealthy()`，`effective_config()` 回退 `last_good`（P22/P23）。

**修复**：

- `RuntimeStateStore.note_execution_result(*, success, suspended=False)`：`suspended=True`
  既不累加失败也不清零（挂起是终态前的正常业务流）；
- `record_execution(..., suspended=False)`：样本 `success_count`/`error_count` 均不加 1，
  另记 `suspended: true`，失败率不被污染；
- `service._execute`：`suspended = stop_reason is APPROVAL_REQUIRED or result.approval_required`，
  传给上面两处。

**效果**：`test_pending_approvals_do_not_degrade_config_health`：连续 3 次挂起后
`execution_failure_streak == 0`、`unhealthy_version_id is None`、
`applied_version_id == "v-current"`、`effective_config()["tools"]["allowed"]` 与挂起前一致；
指标样本 `suspended=true` 且 `error_count == 0`。（`tests/test_n11_health_wiring.py` 中
真实 Provider 失败的阈值用例保持原口径、全部通过。）

## 4. MINOR-1（安全）：审批凭据绑定，内网令牌不能自造「已批准调用」

**根因**：`approved_tool_calls` 是纯请求体字段，任何持有内网令牌的调用方都能直接产生
真实写（P21：`tickets=1`、无审批记录）。

**修复**：

- `runtime/approvals.py`：`call_fingerprint`（工具名 + call_id + 参数）、
  `issue_approval_credential` / `verify_approval_credential`（HMAC-SHA256 over
  `approval_id` + 调用指纹序列）。密钥 `FA_APPROVAL_SIGNING_KEY`；未配置时使用
  **每进程随机密钥**（fail-closed），且**刻意不派生自 `FA_RUNTIME_INTERNAL_TOKEN`**
  （否则令牌泄露仍可伪造）。跨进程部署需显式配置同一密钥。
- `runtime/service.py`：`ExecuteRequest` 新增 `approval_id` / `approval_credential`；
  `_prepare` 在 `approved_tool_calls` 非空时校验凭据，失败 → **403
  `APPROVAL_CREDENTIAL_INVALID`**（在任何工具发现/执行之前）。
- `WeComChannel.approve`：重放时由审批状态机签发凭据并随 `ChannelRunContext` 下发。

**效果**：
- `test_write_authorized_run_matches_channel_approval_switch`（真实 `POST /v1/execute`）：
  无凭据 → 403 且 MCP 0 调用；**用别的参数签的凭据**（篡改）→ 403 且 0 调用；
  凭据正确 → 200、`create_ticket` 真实执行、工单 1 张。
- `test_approval_credential_binds_id_tool_and_arguments`：换 `approval_id` / 改参数 /
  换工具 / 增删调用 / 空凭据 / 空 approval_id → 全部校验失败。

## 5. 回归与验证

- 新增 `tests/test_approval_security_semantics.py`（5 例，全部效果级：自建无元数据 MCP、
  真实企微 aibot 入站、真实 Runtime `_channel_runner` → 真实 `/v1/execute`）。
- 既有审批链路用例（批准/拒绝/回执/幂等/重启后可批准/内置工具）全部保持通过；
  `tests/test_audit_tool_chain_approval.py` 13 passed。
- `tests/test_wecom_runtime_wiring.py` 的挂起回执用例对 `max_segment_chars=120` 敏感，
  因此范围提示放在**工具行**（"仅限此调用"）而不是新增整句，避免审批单号被切到第二段。
- 全量 pytest（干净隔离 worktree `wt-t_d9880af5` = `main` `fb78fb8` + 本卡 patch，
  `-o addopts=""`，`--junitxml`）：**972 passed / 2 skipped / 1 failed（975 例）**，
  失败为 `test_openapi_contract_sync`（见下，跨卡继承）。
- 基线对照（同一 `main` `fb78fb8`，**不打 patch**，同一命令）：
  **966 passed / 2 skipped / 2 failed（970 例）**；多出的 5 例正是本卡新增的
  `test_approval_security_semantics.py`，且**基线失败集合 ⊇ 本卡失败集合**
  → 本卡未引入任何新失败。基线里另外那条 `test_test_cases_reports::test_preset_case_executes_for_real[tool_timeout]`
  是时间抖动（定点复跑通过）。
- 唯一红灯归因：`test_openapi_contract_sync` 在**未打本卡 patch 的基线树**上同样失败 ——
  app spec 多出 `/api/v1/runtimes/self/provider-secrets:resolve`，该路由由 `main` 的
  `a951a0e`（DEF-PV001-01，别的卡）加入 Console 而 `docs/contracts/openapi.json`
  停在 `5c079ee`（未重导出）。本卡未改任何 Console 路由；该文件此刻正被其他 worker
  并发重写（hotspot），故不代其重导出，留待加路由的卡执行
  `scripts/export_openapi.py --output docs/contracts/openapi.json`。
- 定向回归 74 passed：`test_approval_security_semantics`(5) +
  `test_audit_tool_chain_approval`(13) + `test_fr012_no_duplicate_write`(5，**FR-012
  夹具未被审批范围门控误伤**) + `test_wecom_runtime_wiring`(39) +
  `test_def015_approval_control_api`(12)。真实输出见
  `docs/evidence/approval_security_semantics_r1/`（README + 全量/基线/定向日志与 junit）。

## 6. 未做（明确不在本卡范围）

- MINOR-2（未授权工具的幻觉调用产生"可批准却不可执行"的审批单）、MINOR-3（续审分支
  文档/可达性，本卡已让 `pending_more` 真正可达）、MINOR-4（审批项 TTL/损坏告警）、
  MINOR-5（MCP 目录缓存）、MINOR-6（既有会话回填冲突）、MINOR-7（证据可复现性）。
- INFO-1（`ToolSpec.read_only` / `_prepare` 对**调用方自述**的 `read_only` 缺省仍为 True）：
  生产路径上 MCP 发现结果会覆盖 `risk_by_name`，且本卡已让"MCP 未声明"不再等于只读；
  改动该缺省会波及大量直接 `/v1/execute` 调用方的既有契约，留待单独卡评估。
