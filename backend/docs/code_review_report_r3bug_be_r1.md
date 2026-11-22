# 后端代码审查报告：BUG-R3-001（Provider 故障审批误报 executed）修复快审 R1

- **审查任务**：`t_69d056f8`（backend_reviewer）
- **审查时间**：2026-11-22 05:00–05:35 UTC
- **审查对象**：`backend/flash-agent-backend` HEAD `7b74165`（工作区干净，未 push）
  - `c05e19b` fix：runner 结构化结果 + 通道 failed 路径 + manager 稳定错误码
  - `7bc2ddc` feat(console)：502 `APPROVAL_EXECUTION_FAILED` 映射 + 契约重导出
  - `81fc818` test：三层回归（契约/通道/端到端 + Console）
  - `d2db3b8`/`7b74165` docs：探针与证据归档
- **缺陷口径**：`docs/test_report_r3.md` §B6（P2：Provider 故障 → 审批 `executed`、空投递、`already_executed` 不可重试、业务写未发生）
- **审查方式**：**只审查不修改**；不采信实现方自报，全部关键结论由审查方独立重跑或自建探针取证（见 §3、§9）

## 1. 结论

**approved = true**

| 项 | 数量 |
|---|---|
| BLOCKER | 0 |
| MAJOR | 0 |
| MINOR | 2（新增，见 §6 MINOR-01/02） |
| INFO | 3（见 §6 INFO-01/02/03） |
| security_issues | 0 |

修复**正确命中根因**：失败信号在 runner 边界被丢弃 → 现在由 `ChannelRunResult` 显式承载，通道层复用 DEF-015 MAJOR-01 的失败路径（释放 claim + 派生 `failed`），Console 映射 502 稳定错误码并带入如实 `user_message`。WC-006「状态如实」恢复，重试入口恢复，MAJOR-01 机制未弱化。

## 2. 代码走查（逐点）

| # | 位置 | 走查结论 |
|---|---|---|
| C1 | `runtime/channels/runner_result.py:from_execute_result` | 唯一字段映射点：`succeeded/user_message/error/state/stop_reason` 全部带出；`notice` 在失败时**绝不返回空串**（兜底 `DEFAULT_FAILURE_NOTICE`）；`failure_code` 仅含 `RUNNER_<STOP_REASON|STATE|FAILED>`，不含 Provider 原始报文（无信息泄漏）。 |
| C2 | `runtime/service.py:_channel_runner` | 异常分支与 `succeeded=false` 均返回结构化失败；成功分支走 C1 映射。**未再出现**「只取 `final_content`」。 |
| C3 | `runtime/channels/wecom.py:handle` | 入站普通消息同样 `normalize_runner_result`；失败 → `status=failed` + 故障提示分段，不再报 `replied`。 |
| C4 | `runtime/channels/wecom.py:approve` | 失败 → `ApprovalStore.release()`（`claimed=false`/`failed=true` 落盘）+ `status=failed` + `reply=notice`；与 MAJOR-01 的异常/`no_runner` 路径同构。`mark_executed` 只在成功路径调用（关键断言）。 |
| C5 | `runtime/channels/manager.py:approve` | `executed|failed` 都投递；`failed` 返回 `ok=false` + `error_code=APPROVAL_EXECUTION_FAILED` + 带 `user_message` 的 message。`RunnerCallback` 与 wecom 同源导入，消除双份契约漂移。 |
| C6 | `console/api/routes/resources.py` | Runtime NACK → `_APPROVE_ERROR_STATUS[APPROVAL_EXECUTION_FAILED]=502`；审计写 `outcome=failure` 并提交；文案带故障提示与「可再次批准重试」。 |
| C7 | 状态机 | 存储 `status` 仍为 `approved`，对外派生 `executed > failed > 存储状态`；`claim()` 只拦 `executed/claimed`，故 `failed` 后可再领权；`mark_executed()` 清 `failed` 标记。重试成功只执行一次由 claim + `already_executed` 双重保证。 |
| C8 | 同类吞错点 | 全仓 runner 回调调用点仅 2 处（`wecom.handle`、`wecom.approve`），均已归一；`runtime/channels/` 仅 `wecom.py` 一个通道实现，无并行实现遗漏；`control_client` 失败转 NACK 不吞错。 |

## 3. 独立验证证据（审查方亲跑，2026-11-22）

### 3.1 端到端探针（不采信自报，自行重跑实现方探针）

```text
$ .venv/bin/python docs/evidence/bug_r3_001/probe_after_fix.py   # 真实 Runtime create_app
                                                                 # + 真实 HTTP mock-llm(error_500)
                                                                 # + 真实 ChannelManager/WeComChannel/ApprovalStore
                                                                 # + 真实 HTTP 出站 sink
EXIT=0；[PASS] 计数 = 20；[FAIL] 计数 = 0
结论：PASS：Provider 故障 → failed（不 executed）+ 故障提示投递 + 可重试且只执行一次
```

覆盖要点（探针本身断言）：`ok=false`、`error_code=APPROVAL_EXECUTION_FAILED`、`status=failed`、`item.executed=false`、
存储 `executed=false/claimed=false/failed=true`、`reply` 为 Runtime `user_message`、出站真收到该文案、
session 无伪造 assistant（`roles==["user"]`）、故障期模型调用 1 次；恢复后重试 `executed`、标记清除、模型 1→2；
重放 `already_executed` 且模型调用不再增加。

### 3.2 全量回归（一次）

```text
$ .venv/bin/python -m pytest -o addopts="" -q --junitxml=<scratch>/junit.xml
616 passed, 1 skipped, 1 warning in 533.53s   EXIT=0
junit 权威计数：tests=617 failures=0 errors=0 skipped=1 time=531.017
```

### 3.3 定向回归（8 用例 = 三层 + Console 502）

```text
$ .venv/bin/python -m pytest -o addopts="" -q \
    tests/test_bug_r3_001_provider_failure.py \
    tests/test_def015_approval_control_api.py::test_approve_provider_failure_is_502_failed_and_retryable
8 passed, 1 warning in 3.01s
```

### 3.4 变异验证复核（审查方自行注入，非只读实现方日志）

变异体：`runtime/service.py::_channel_runner` 成功分支还原为 `ChannelRunResult(reply=str(result.get("final_content") or ""))`（即丢弃 `succeeded`）。

| 阶段 | 结果 |
|---|---|
| 基线（修复态） | **8 passed** |
| 变异 | **1 failed / 7 passed** — `test_end_to_end_provider_500_approval_failed_then_retry`（`assert failed["ok"] is False` 失败，故障被误报成功） |
| 还原（`cp` 备份回写） | **8 passed**，`git status --porcelain` 为空 |

结论：断言对根因敏感，变异 red→green 可复现；实现方日志（1 failed/7 passed）与审查方复跑**一致**。

### 3.5 契约核对（自行重导出，不采信 sha 自报）

```text
$ .venv/bin/python scripts/export_openapi.py --output <scratch>/openapi_export.json --repo-output <scratch>/...
wrote openapi_export.json (81 paths)
sha256(重导出) = 6cdbdc3b33deeed026cfd5ae8c771dcd614af16f14e2947d64f658765396a9e4
sha256(项目副本 docs/contracts/openapi.json) = 6cdbdc3b…a9e4   → cmp BYTE-IDENTICAL
sha256(仓库副本 backend/.../docs/contracts/openapi.json) = 6cdbdc3b…a9e4 → cmp BYTE-IDENTICAL
```

契约内含 `APPROVAL_EXECUTION_FAILED` 的 502 描述（`/api/v1/channels/{channel_id}/approve`）。重导出产物已移出仓库，树保持干净。

### 3.6 不回归抽查（权限 / CSRF / 409 / MAJOR-01）

```text
$ .venv/bin/python -m pytest -o addopts="" -q \
    tests/test_def015_approval_control_api.py tests/test_minor09_channel_atomic.py
14 passed, 1 warning in 23.97s
```

含：`decided_by` 取登录用户 + `already_executed` 重放、`already_decided → 409`、`channels:write` 缺失 + CSRF 缺失拒绝、
runner 异常 → failed 列表可重试、`no_runner → 503`、原子 claim。MAJOR-01 失败路径代码未被删改（`release()` 仍先于返回/抛出）。

## 4. 重点核销表（任务 §重点）

| 核销项 | 结果 | 证据 |
|---|---|---|
| error_500 注入 → 批准 → **failed 非 executed** | ✅ | §3.1（20/20）、`tests/…provider_failure.py` e2e |
| claim 释放（`claimed=false`、落盘） | ✅ | §3.1；`ApprovalStore.release()` 落盘断言 |
| 重试成功仅执行一次 | ✅ | §3.1（模型 1→2，重放不增）；§3.6 幂等重放 |
| user_message 如实（回给用户 + 投递 + 502 文案） | ✅ | §3.1（出站真收到）；§3.6 Console 502 用例 |
| 普通入站路径同类吞错已一并处理 | ✅ | `wecom.handle` 归一 + 入站失败用例（不报 `replied`） |
| 正常批准 executed 仅一次 | ✅ | §3.1/§3.2 |
| 重复批准 already_executed / 409 | ✅ | §3.6 |
| 权限 + CSRF 抽查 | ✅ | §3.6（403/CSRF 用例） |
| MAJOR-01 机制不弱化 | ✅ | §3.6；`release()` 逻辑未改，`failed` 参与派生状态 |
| 变异验证复核 | ✅ | §3.4（red 1 failed/7 passed → green 8 passed） |
| 全量 pytest 一次 | ✅ | §3.2（616 passed/1 skipped/0 failed，junit 617） |
| 契约核对 | ✅ | §3.5（81 paths，两副本逐字节一致） |
| 新发现问题分级 | ✅ | §6（2 MINOR + 3 INFO） |

## 5. 安全审查清单

| 项 | 结论 |
|---|---|
| SQL 注入 / 新 SQL | N/A（本修复无 SQL 变更） |
| 认证与权限（审批 API） | 未变：`require_global(CHANNELS_WRITE)` + CSRF 中间件；抽查用例通过 |
| 敏感信息硬编码 / 泄漏 | 无。失败对外仅 `user_message`（产品文案）与稳定码；Provider 原始 `error` 只进内部字段，未出现在响应/审计/落盘 `failed_error` |
| 输入校验 | `normalize_runner_result` 对 `Any` 输入做类型分派；`failure_code` 由枚举值构造，无注入面 |
| 错误信息暴露细节 | 无堆栈/内部报文外泄；异常分支仅记录 `type(exc).__name__` 到日志，对外固定文案 |
| 审计 | 变更不影响既有审计；失败路径 `outcome=failure` + `error_code` 落库并 commit |
| 越权/重放 | claim 原子性未变；`decided_by` 仍取登录用户 |

**security_issues = 0**

## 6. 新发现问题分级

### MINOR-01（新）：失败重试时同一 user 指令被重复注入执行上下文

- **证据（审查方自建真实探针）**：真实 Runtime + 真实 HTTP mock-llm + 真实通道装配，
  error_500 → 批准 failed → 恢复 → 重试成功，观测 mock-llm 实际收到的请求体：

```text
after failed attempt : session = [{"role":"user","content":"新建一个测试任务：REVIEW-RETRY-DUP"}]
after successful retry: session = [user(同文本), user(同文本), assistant("…已收到你的请求。")]
mock request #0: 1 messages, roles=['user']          # 故障尝试
mock request #1: 2 messages, roles=['user', 'user']  # 重试请求：同一指令出现两次
```

- **根因**：失败尝试走的是「`/v1/execute` 正常返回但 `succeeded=false`」，`_execute()` 末尾的
  `append_session_turn()` 已把该 user 轮落盘（assistant 空内容被过滤）；重试时
  `history + messages[-1:]` 又追加同一 user 轮，于是单次重试请求里指令重复。
  （旧实现重试不可达，故该现象本次修复后才出现。）
- **影响**：重试请求上下文污染；带写工具的通道里，同一指令出现两次有诱导**同一轮内重复工具调用**的风险
  （`EffectLedger` 默认幂等键 `name:call.id`，跨调用不去重）。本次端到端用例只统计模型调用次数，
  未覆盖「重试请求 messages」与真实业务写次数，故未被发现。
- **建议**：失败路径不落该 user 轮（或落 `failed` 标记轮并在构造 messages 时剔除），
  或对连续相同 user 内容去重；并补断言：重试时 `messages` 长度/角色序列与业务写调用次数。
- **严重度理由**：不改变「失败/成功状态如实」与「成功执行一次」的核心验收；业务写重复需模型二次自发调用，未实测发生 → MINOR。

### MINOR-02（测试缺口）：重试语义的断言覆盖不足

- 端到端用例断言「模型调用次数 1→2」，但未断言重试请求的上下文（见 MINOR-01）与业务写副作用次数；
- 层 2 通道用例直接注入 `ChannelRunResult`，`_channel_runner` 的字段映射仅由层 1 与 e2e 覆盖（实现方已在
  `docs/fix_log_backend_bug_r3_001_20261122.md` §4.2 自述）。建议后续在 e2e 用例追加上述断言。

### INFO-01：字符串 runner 兼容路径仍会把空串当成功

`normalize_runner_result("")` → `succeeded=True`（向后兼容既有注入）。真实 `_channel_runner` 不会产生空串成功
（`flash_runner` 对空回复返回 `INCOMPLETE`），故生产不可达；但第三方注入若返回空串，仍会复现
`executed + MESSAGE_TEXT_REQUIRED`。建议后续对「空字符串」也转失败（需评估兼容面）。

### INFO-02：`_APPROVE_HTTP_STATUS["failed"]=502` 分支当前不可达（防御性代码）

`manager.approve()` 对 `failed` 返回 `ok=false`，`_dispatch_channel_command()` 会先抛
`ApiError(502, APPROVAL_EXECUTION_FAILED)`，因此 Console 内 `status_value=="failed"` 的
`_APPROVE_HTTP_STATUS/_APPROVE_FAILURE_CODES` 分支正常路径走不到（仅当 manager 改为 `ok=true` 时生效）。
非缺陷，建议加注释标注「防御性/未来兼容」，避免误导维护者。

### INFO-03：Mapping 型 runner 的兼容语义变化

`normalize_runner_result` 把任意 `Mapping` 当 `/v1/execute` 返回体处理：缺少 `succeeded` 键的 Mapping 会被判失败
并丢弃其正文。旧契约只允许 `str`，无合规的 Mapping runner，影响可忽略；若未来支持第三方 Mapping 适配器，需先约定必修字段。

## 7. 测试缺口汇总

1. 失败 → 重试的**请求上下文**与**业务写副作用次数**未断言（MINOR-01 的直接盲区）。
2. Console 侧 502 用例使用 `FakeHub` 注入 ACK 形状，未走真实控制面；但真实 NACK 结构由
   `runtime/control_client.py::_handle_channel_command` 代码走查 + manager 真实 e2e 结果共同印证，风险低。
3. 前端对 `status=failed` 的展示/重试入口不属本卡范围（另有卡片）。

## 8. 正面观察

- 修复把「是否成功」提升为显式契约，且保留了唯一映射点，避免多处各自解释 `/v1/execute` 返回体；
- 失败文案复用 Runtime `user_message`，用户与运维看到的失败原因一致，且不透传 Provider 原始错误；
- 失败路径与 MAJOR-01 共用 `release()`，两条失败路径（异常 / 结构化失败）语义一致，无分叉；
- 实现方主动披露「层 2 对 `_channel_runner` 变异不敏感」的覆盖边界，证据链（探针/变异/全量/契约）可复核且与审查方复跑一致。

## 9. 工作区与清理

- 审查期间仅临时改 `runtime/service.py` 做变异，已用备份回写并 `git status --porcelain` 为空；
- 契约重导出产物写在临时 scratch，仓库内误生成的 `openapi_export_repo.json` 已删除；
- 未 push、未改测试/业务代码、未起长期容器；临时 scratch：`/opt/data/profiles/backend_reviewer/cache/scratch/r3rev/`。

## 10. 附录：审查方自建探针关键输出（MINOR-01 证据）

```text
channel qa-test-wecom credential missing secret_env=FA_WECOM_BOT_SECRET secret_ref=-
approval runner failed approval=5ea7a578-ae27-45cd-9018-290f0aaf9518 code=RUNNER_PROVIDER_ERROR
== after failed attempt ==
status: failed ok: False error_code: APPROVAL_EXECUTION_FAILED
session: [{"content": "新建一个测试任务：REVIEW-RETRY-DUP", "role": "user"}]

== after successful retry ==
status: executed ok: True
session: [{"content": "新建一个测试任务：REVIEW-RETRY-DUP", "role": "user"}, {"content": "新建一个测试任务：REVIEW-RETRY-DUP", "role": "user"}, {"content": "这是 Mock LLM 的回答：已收到你的请求。", "role": "assistant"}]

user turns containing the instruction: 2
model requests: 2
OBSERVED: retry request context contains the same user instruction 2 times (history user turn + new user turn)
mock request #0: 1 messages, roles=['user']
mock request #1: 2 messages, roles=['user', 'user']
```

**最终判定：approved = true（0 BLOCKER / 0 MAJOR / 2 MINOR / 3 INFO / security_issues=0）**；
MINOR-01/02 建议随下一轮小改动修复（不阻塞本次交付与下游卡片）。
