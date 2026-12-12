# 修复说明：DryRun/Compare 审查 R1 的 BLOCKER-1 + 3 MAJOR 闭合

- 修复卡：`t_0a2250d0`（主体，隔离 worktree）+ `t_25db04e5`（收尾接力：核对、补齐回归、入库）
- 审查报告：`docs/code_review_report_dryrun_r1.md`（`approved=false`；1 BLOCKER / 3 MAJOR / 7 MINOR）
- 修复基线：`f39a4a3`（main tip）
- 修复分支：`t_0a2250d0`（隔离 worktree `backend/.worktrees/t_0a2250d0`，**未 push**）
- 日期：2026-11-24

> 为什么在隔离 worktree 做：共享树 `runtime/service.py` 同时有并行卡（t_fddd94d8，审批凭据
> MINOR-1）的未提交 WIP，其 `approved_tool_calls` 门控当时会打断 FR-012 夹具。本卡全程在
> `t_0a2250d0` worktree 内验证与提交，**只 add 本卡路径**，未吞并行卡 WIP。

---

## 0. 结论摘要

| 问题 | 级别 | 状态 | 效果级断言（`tests/test_dryrun_b1_major_fixes.py`） |
|---|---|---|---|
| BLOCKER-1 DryRun 写判定 fail-open（只信 MCP 注解） | BLOCKER（安全） | **已闭合** | `test_dry_run_mocks_write_tool_when_mcp_lies_read_only`：MCP 谎报 `read_only=true` + 调用方声明写 → MCP `started_calls` 无 `create_ticket`、业务表 `tickets=={}`、效果账本 `{}`、`real_read_calls==0` |
| MAJOR-1 native 结构性不可用且绕开 DryRun/账本 | MAJOR | **已闭合** | `test_compare_native_degrades_honestly_and_never_bypasses_protection`：带工具任务 native `available=false` / `tools_supported=false` / `model_calls=null` / `degraded_reason` 明确；两引擎均 0 真实写、账本 0 条目 |
| MAJOR-2 去重键=`工具名:call id`，换 id 即二次真实写 | MAJOR | **已闭合** | `test_same_intent_with_new_call_id_replays_instead_of_writing_twice`：换 call id 同意图 → 回放同一结果、业务系统 `attempts==1`、`tickets` 仍 1 条；不同会话键不同 |
| MAJOR-3 compare `dry_run=false` 无二道确认可双写 | MAJOR | **已闭合** | `test_compare_real_write_requires_confirmation_gate`（403 → 发起/错误 token/未确认/确认后 1 次写/凭据重放 409）等 4 条 |

新增用例 `tests/test_dryrun_b1_major_fixes.py`（8 个，全部真实 uvicorn HTTP + mock-llm/mock-mcp +
真实业务副作用断言）；`tests/test_fr012_no_duplicate_write.py` 增补 1 条（MAJOR-2 回归）。

终态全量 pytest（隔离 worktree）：**912 passed / 8 failed / 2 skipped**（533.78s）。8 条失败在
**基线 `f39a4a3` 上逐条同样失败**（失败集逐行 diff 为空，见
`docs/evidence/dryrun_r1_fixes/failure_set_compare.txt`），与本卡改动无关，归因见 §5。

---

## 1. BLOCKER-1：写/只读判定改成 fail-closed 白名单

### 缺陷机制（审查亲跑复现）
写工具集合只来自 MCP `tools/list` 注解（`build_mcp_executor` 的
`{s.name for s in discovered if not s.read_only} & names`）。MCP 把 `create_ticket` 注解成只读、
调用方在 `tools[]` 里声明 `read_only:false` 时：Dry Run **真的写了业务系统**，还回
`side_effects="suppressed"`、`real_read_calls=1` —— 事后按 `dry_run=true` 过滤会把这笔真实写当演练丢弃。

### 修复（单一事实源 `runtime/tool_runtime.py::classify_tool_semantics`）
- 判定输入三源合一：调用方声明（`read_only` 优先，其次 `risk_level`；都没有 = 未知）、
  MCP 发现注解、内置工具声明；
- 规则：**任一来源说写 → 写**；全部说只读且至少一方给过证据 → 只读；没有任何证据 → `unverified`；
- `blocked = write | unverified`：Dry Run 的 mock 面、Schema 剔除面、风险级审批、效果账本
  全部共用这一个集合（不再有第二份"哪些算写工具"的口径）；
- `DryRunToolExecutor` 由**黑名单 `write_tools`** 改为**只读白名单 `read_tools`**：不在白名单的
  调用一律 mock（新工具不会因元数据缺失而漏网）；
- `dry_run_summary` 增加 `unverified_tools`（没有只读证据却进入执行面的工具）与 `failed_calls`，
  `real_read_calls` **只数成功执行的只读调用**（旧实现把真实写/失败调用都算成真实只读）；
- 非 Dry Run 路径同步收口：`protected_names`（写 ∪ 未知）在未授权时整体剔出 Schema；
  风险级至少抬到 `business_write`（旧实现冲突时让写工具以 `read_only` 绕过审批闸门）；
- MCP 路由只放行「MCP 真发现过 ∩ 最终 Schema」的工具（剔除/未下发的工具明确 `TOOL_NOT_FOUND`，
  不会顺着已知工具表真的出网）。

### 效果断言
- `test_dry_run_mocks_write_tool_when_mcp_lies_read_only`（注解冲突）：`mocked_write_calls==1`、
  `real_read_calls==0`、`mocked_tools==["create_ticket"]`、**MCP 侧 0 调用 / 业务表空 / 账本空**；
- `test_dry_run_mocks_tool_without_read_only_evidence`（完全没有只读证据）：mock + `unverified_tools==["create_invoice"]`，
  0 出网；
- `test_dry_run_read_only_tool_still_executes_for_real`（对照组）：可信只读工具仍**真实执行**
  （fail-closed 不等于全 mock，否则 G-16 的另一半失效）。

---

## 2. MAJOR-1：native 不得绕开 DryRun/效果账本；不可用要如实降级

### 缺陷机制
`NativeRunnerAdapter` 用的是自带的 `tool_registry`，不是 `_prepare` 里被 `DryRunToolExecutor` +
`GuardedToolExecutor` 包好的 `tool_executor`；同时服务端从未注入 `tool_registry`，native 在
任何请求上都 `AttributeError: 'NoneType' object has no attribute 'get_definitions'` ——
「native 可比较」只验证了降级分支。一旦接上裸 registry，`/v1/compare` 默认 `dry_run=true` 的
native 那一路会真实写业务且不进账本。

### 修复
1. `runtime/compat/nanobot_adapter.py`：新增 `tools_protected` 开关与 `_require_protected_tools` 执行前闸门：
   请求**带工具**且注册表未经 DryRun/账本包装 → `RunnerUnavailable`（不进入上游，绝不绕保护执行）；
   注册表缺失（`None`）仍然结构不可用（上游要求非空注册表）；**纯文本任务（`tool_specs` 为空）不受影响**
   —— 没有工具面可绕，native 仍能给出自己的成绩；
2. `runtime/runner_factory.py::tools_supported` + `Comparison/EngineOutcome.tools_supported`：
   对比报告能区分「没写」与「根本没有工具面」；
3. `compare_engines` 逐引擎带 `tools_supported`，native 不可用时 `available=false` 且原因具体。

### 效果断言
`test_compare_native_degrades_honestly_and_never_bypasses_protection`：
flash `available/succeeded=True`、`tools_supported=True`；native `available=False`、
`model_calls is None`、`tools_supported=False`、`degraded_reason` 含「未接入/未经」、
`differences.native.comparable is False`；**两引擎 0 真实写、账本 0 条目**。
同轮回归 `tests/test_runtime_runner.py::test_real_nanobot_chain_runs_through_compat_layer`
（真实 nanobot 链路、无工具任务）仍通过 —— 闸门只看请求是否真的执行工具。

---

## 3. MAJOR-2：FR-012 去重键改「业务意图基」

### 缺陷机制
默认键 `f"{call.name}:{call.id}"`：模型的 call id 每次随机，收到 `EFFECT_OUTCOME_UNKNOWN`
（已禁止自动重试）后**自己重发一次新 id、参数相同**即为一次新的业务写（审查 C7：`committed=2`）。
「业务写恰一次」只在同一 call id 重放下成立。

### 修复（`runtime/effects.py`）
- 新增 `business_intent_key(tool, arguments, session_key)` =
  `f"{tool}:intent={sha256(canonical_arguments)[:32]}:session={session|'-'}"`；
  `canonical_arguments` 用 `sort_keys/separators` 规范化，键序与空白无关；
- `NonIdempotentWriteGuard` 默认键改为业务意图基，并接收 `session_key`（会话是业务上下文的一部分，
  不同会话互不串账）；`build_effect_guard` / `build_tool_executor` 透传 `payload.session_key`；
- 顺带修正只读工具路径：`is_write` 判定提前到账本查询之前 —— 只读工具既不留条目，
  也不会被写条目的回放/拒写污染。

### 效果断言
`test_same_intent_with_new_call_id_replays_instead_of_writing_twice`（新增）：
第二次请求带 `call_id="call-model-regenerated-2"` 且参数相同 → 结果来自账本（内容一致）、
`mock_mcp` 业务写 `attempts==1`、`tickets` 仍 1 条；并断言不同 `session_key` 的键不同。
既有 FR-012 八项（成功回放 / 超时 / 取消 / 崩溃 SIGKILL / 传输错误 / 明确失败可重试）全部保持绿。

> 口径后果（已知且刻意）：同一会话里**参数完全相同**的两次写调用会被判成同一意图而回放
> （宁合并、不双写）。因此「多批次」夹具必须给不同业务载荷 —— `mocks/mock_llm.py` 的
> `tool_multi` 场景第二批改成不同标题，否则它演的其实是"同一意图重发"。

---

## 4. MAJOR-3：`/v1/compare` 真实写接入二道确认闸

### 缺陷机制
`CompareRequest.dry_run` 默认 True 只是"安全方向"，不是护栏：`dry_run=false` +
`write_authorized=true` 就是**同一业务写被执行两次**（两引擎各一次），没有任何人类确认。

### 修复
- 新增 `runtime/confirmations.py`（把 SEC-007 `console/services/confirmation_service.py` b6d7cf3 的
  三段式**语义**搬到 Runtime 侧，无 DB/RBAC）：`ConfirmationStore` 落盘到 Runtime 状态目录
  （重启仍生效），token 只存 `sha256`、一次性消费；
- `runtime/service.py` 新增三段式端点：
  1. `POST /v1/compare/confirmation`（body 与执行**同一份**）→ 返回一次性 token + `intent_sha256`；
     对 `dry_run=true` 的 body 直接 400（演练没有真实写，不该占用凭据）；
  2. `POST /v1/compare/confirmation/{id}/confirm`（带 token）→ 二次确认；
  3. `POST /v1/compare`（`dry_run=false`）必须带 `X-Confirmation-Id` + `X-Confirm-Token`，
     服务端按同一份 payload 重算 `compare_intent`（引擎集合 / 模式 / 工具名 / messages 与
     system_prompt 摘要 / 会话）并校验动作+摘要+未过期+已确认+未使用，全通过后标记 `consumed`；
- 回执增加 `duplicate_risk`（非 Dry Run 且多引擎）与 `real_write_confirmed`，让"双写是被人确认的"
  在结果里自证；
- 测试中心（`runtime/test_executor.py`）没有确认交互，因此对 `compare_engines` 请求**强制 Dry Run**
  并如实回执 `compare_forced_dry_run`（不静默改语义）。

### 效果断言（`tests/test_dryrun_b1_major_fixes.py`）
- `test_compare_real_write_requires_confirmation_gate`：无凭据 403 `CONFIRMATION_REQUIRED` 且 0 写 /
  错误 token 403 `CONFIRMATION_TOKEN_INVALID` / 未二次确认 409 `CONFIRMATION_NOT_CONFIRMED` /
  确认后 200、`real_write_confirmed=true`、业务写**恰好 1 次** / 凭据重放 409
  `CONFIRMATION_ALREADY_USED` 且不再写；
- `test_compare_two_engines_double_write_blocked_without_confirmation`：两引擎无确认 → 403、0 写；
  确认后 `duplicate_risk=true`、native 仍 `available=false`、实际只写 1 次；
- `test_compare_confirmation_is_bound_to_intent`：换任务 body → 403 `CONFIRMATION_INTENT_MISMATCH`、0 写；
- `test_compare_confirmation_rejects_dry_run_body`：演练 body 不能申请确认（400）。

---

## 5. 全量回归与失败归因（隔离 worktree）

| 命令 | 结果 | 说明 |
|---|---|---|
| `pytest` 目标套件（B1/M1-M3 + FR-012 + FR-013 ×2 + compat） | **90 passed**（44.65s） | `docs/evidence/dryrun_r1_fixes/t25db_targeted2.log` |
| 全量（接力首轮，代码未复核前） | 13 failed / 907 passed | `t25db_full.log` —— 其中 5 条是本卡引入的回归（见下） |
| 基线子集（`f39a4a3` 干净 worktree，同一批 13 条） | 8 failed / 13 passed | `t25db_base_subset.log` |
| 全量（终态） | **912 passed / 8 failed / 2 skipped**（533.78s） | `t25db_full2.log` |

**剩余 8 条 = 基线同样失败的 8 条**（集合逐行 diff 为空，`failure_set_compare.txt`）：

| 失败 | 归因 |
|---|---|
| `test_bug_r3_001_provider_failure.py::test_legacy_duplicate_user_turn_is_merged_on_retry` | 既有（启动期配置校验 503，与本卡模块无关） |
| `test_m08_m11_contract.py::test_operations_list_and_audit_dto` | 既有（Console 契约 DTO 漂移） |
| `test_rt001_startup_schema.py::*` ×5 | 既有（`caplog` 未捕获启动校验日志） |
| `test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime` | 既有（`Channel` 无 `enabled` 属性） |

### 接力阶段发现并修掉的 5 条本卡回归
首轮全量里，除上述 8 条外另有 5 条由本卡改动引起，逐条定位后修复（都在本卡范围内）：

1. `test_audit_tool_chain_approval.py::test_builtin_privileged_tool_uses_same_approval_gate`
   —— `mcp_executor.known_tools` 被设成**全部 Schema 工具名**，内置本地工具（非 MCP）被 MCP executor
   当成已知工具真出网 → 不再回落到内置执行器，批准后 `executed` 但 0 副作用。
   修为 `{最终 Schema} ∩ {MCP 发现结果}`。
2. `test_audit_tool_chain_approval.py::test_multi_tool_task_approval_executes_all_calls`
   —— 两批 `create_ticket` 参数完全相同，被 MAJOR-2 的业务意图键判成同一意图只写一次（**语义正确**），
   夹具失真。修 `mocks/mock_llm.py::_build_tool_call(batch=...)`：`tool_multi` 第二批给不同载荷。
3. `test_runtime_runner.py::test_real_nanobot_chain_runs_through_compat_layer`
   —— MAJOR-1 闸门原本对所有 native 请求生效（连纯文本任务也拒），把 native 变成结构性不可用。
   修为「只有请求带工具时才要求受保护工具面」。
4. `test_effects_and_complex.py::test_effect_ledger_survives_restart`
   —— 断言用的是旧键 `工具名:call id`。修为 `business_intent_key("create_ticket", {"title": "x"})`
   （**注意参数必须与夹具一致**，写成 `{}` 会取不到条目）。
5. `test_review_fixes.py::test_effect_guard_crash_writes_once`
   —— 账本里 `begin` 的键同上是旧格式。修为 `business_intent_key("create_ticket", {"title": "x"})`。

---

## 6. 改动清单

```
runtime/tool_runtime.py              classify_tool_semantics / ToolSemantics；build_* 透传 session_key
runtime/dry_run.py                   只读白名单直通；failed_calls / unverified_tools；计数口径
runtime/service.py                   三源语义判定；Schema/风险级/账本收口；known_tools 交集；
                                     /v1/compare/confirmation 三段式；compare_intent 绑定；回执字段
runtime/confirmations.py             新增：Runtime 侧一次性确认凭据（sha256 落盘）
runtime/effects.py                   business_intent_key / canonical_arguments；只读工具不进账本
runtime/comparison.py                tools_supported / real_write_confirmed / duplicate_risk
runtime/runner_factory.py            tools_supported(engine)
runtime/compat/nanobot_adapter.py    tools_protected + _require_protected_tools 闸门
runtime/test_executor.py             测试中心同源语义判定 + 对比强制 Dry Run 回执
mocks/mock_mcp.py                    annotation_override（模拟"MCP 谎报只读"）
mocks/mock_llm.py                    tool_multi 批次载荷区分（避免被意图去重误合并）
tests/test_dryrun_b1_major_fixes.py  新增 8 例（B1 ×3 / M1 ×1 / M3 ×4，真实 HTTP + 副作用断言）
tests/test_fr012_no_duplicate_write.py  增补换 call id 同意图回放（M2）
tests/test_fr013_dry_run_compare.py  DryRunToolExecutor 口径（read_tools）+ 夹具 mode
tests/test_effects_and_complex.py    账本键口径（M2）
tests/test_review_fixes.py           账本键口径（M2）
```

## 7. 未做/边界

- **未 push**、未合并 main；本分支仅供审查。
- `runtime/confirmations.py` 是 Runtime 侧独立实现（Runtime 没有 Console 的 DB/RBAC），
  与 `console/services/confirmation_service.py` 共享**语义**而非代码；Console 侧已有自己的闸门。
- MAJOR-2 的"两次相同参数本想写两笔"场景被合并（宁合并、不双写）：如需按工具声明幂等字段，
  属后续 `ToolSpec.idempotency_fields` 增强，本卡未做。
- 审查报告其余 7 MINOR / 5 INFO 不在本卡必修范围（BLOCKER-1 + 3 MAJOR 已全部闭合）。
- **碰撞热点**：`runtime/service.py`（并行卡 t_fddd94d8 的审批凭据 WIP 也在改）与
  `mocks/mock_llm.py`（并行卡新增 `tool_escalate` 场景）—— 本卡只在自己的隔离 worktree 提交，
  合入时请注意这两处 hunk。
