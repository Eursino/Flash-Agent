# 工程日志：v1.1.1 F3 P1-1 / P2-1（工具级执行失败 → failed 可重试；partial 明细）

- **卡片**：`t_164d4d47` [v1.1.1][F3 P1] 工具级执行失败被记为 executed（审批回执失真/无重试）
- **基线**：`main@227ea8a`（v1.1.1 真实浏览器复测所用 backend）
- **分支**：`v1.1.1/fix-f3-tool-fail`（未 push、main 未动、前端零改动）
- **修复 commit**：`1974ac4`；证据 commit：本文件所在 commit
- **依据**：`docs/test_report_v111_journey.md` §4 P1-1 / P2-1（tester 卡 `t_f215ae00`）
- **改动面**：4 文件 / +256 / −28（产品代码 2：`runtime/channels/runner_result.py` +67、
  `runtime/channels/wecom.py` +203；用例 2：新增 `tests/test_v111_f3_tool_fail.py` 8 例 +
  `tests/test_local_exec_skill_workspace.py` 的 workdir 穿越/超时两例改判 `failed`）

## 1. P1-1：工具级失败不再是「已执行」

**现象（tester 亲跑，F3-13）**：mock 场景让 `local_exec` 调用回 `is_error=true /
TOOL_NOT_FOUND`（等价 MCP 工具下线 / `tools.local_exec=false`），模型仍能给出收尾文本。
企微回复「批准 <id>」后：

- 审批 `status=executed`、`executed=true`、`executed_tool_calls=[{ok:false, TOOL_NOT_FOUND}]`；
- 回执「**已批准并真实执行**：根据工具结果… 本次执行工具：local_exec」；
- 再回复「批准 <id>」→ `已处理过（当前状态：executed）`：**privileged 写操作「假成功」且
  人类没有任何恢复路径**。

**根因（代码级）**：`WeComChannel.approve()` 只用 `run.succeeded`（模型是否收尾）分流：

| 位置 | 旧行为 |
|---|---|
| `runtime/channels/runner_result.py` | `executed = executed_tools > 0`；`is_error` 只进 `executed_tool_calls`，「本批是否全部成功」没有投影 |
| `runtime/channels/wecom.py::approve()` | `if not run.succeeded and run.executed` → partial；`if not run.succeeded` → failed；否则无条件 `mark_executed()` |
| `ApprovalStore.mark_executed()` | 无条件写 `executed=True`，终态不可重试 |

于是「工具失败 + 模型仍收尾（`state=completed`）」落成成功终态。

**修复**：

| 点 | 改动 |
|---|---|
| `ChannelRunResult`（唯一字段映射点） | 新增 `failed_tool_calls` / `successful_tool_calls` / `all_tool_calls_ok` / `tool_failure_code=TOOL_CALL_FAILED` / `tool_failure_notice`。失败回执只由**工具回执**生成（工具名 + 错误码 + 已成功的部分），**绝不**把模型编造的收尾文本当执行结果回给人类（P1 的失真来源正是那句话） |
| `approve()` 终态判定 | 新增分支：`run.failed_tool_calls` 非空 → `ApprovalStore.mark_failed()`（释放领取权 + `failed=True` + 写 `result{status:failed, error, executed_tool_calls, reply}`）；顺序放在 partial / failed / 成功分支**之前**，即「本批 approved_tool_calls 全部 ok=true」是 executed 的必要条件，不再只看 `run.succeeded` |
| `ApprovalStore.mark_failed()` | 新方法（`release()` 委托它，语义不变）：合并逐条回执、**把已成功（ok=true）的调用从 `pending_tool_calls` 移出** —— 重试只重放失败的那批，已产生副作用的调用不会被重复执行（非幂等命令安全）。`result` 落库，审批单不再是 `result=null` |
| `mark_executed()` | 同一 `(name, call_id)` 的**最新回执覆盖**旧回执：失败后重试成功时，审批单不能一边 `executed=true` 一边显示上次的 `ok=false` |
| `extend()`（续审分支） | 只有 `ok` 不为 False 的调用才算「已执行」并从待执行范围移出；失败项仍待执行（旧实现会把失败项当已执行删掉，并在回执里标「已执行，批准也不会重复执行」——同一个「假成功」缺陷的续审分支） |
| `approval_notice()` | 「本次审批单已执行」只列成功调用；失败调用单列「上次尝试失败的调用：local_exec（TOOL_NOT_FOUND）（仍在待执行范围，批准后会重试）」 |
| 企微文本指令回执 | 无需改动：`failed` 分支原本就写「审批已通过，但本次执行失败（未产生或未完成业务变更）。**可再次回复「批准 <id>」重试**」 |
| Console | 无需改动：`failed` → 502 `APPROVAL_EXECUTION_FAILED` +「审批已通过，但本次执行失败：…（可再次批准重试）」；`failed` 在企微入站闸门里本来就是可重试态（FIX-F3P0 R1） |

「只执行一次」语义不变：`claim()` 仍只放行第一个调用者；`executed=True` 仍是真终态
（再批准 `already_executed` / 企微 `already_decided`）。

## 2. P2-1：partial 分支补 `executed_tool_calls`

partial（`executed=true + partial=true`，本批调用全部成功但后续轮次没走完）的 outcome 新增
`executed_tool_calls`（与成功分支同构）。回执称「工具调用成功 N 次」时，Console/审计可核验
「成功的是哪一条」。审批项 `executed_tool_calls` 与 `result.executed_tool_calls` 一致
（`mark_executed()` 合并同一份数据）。

## 3. 证伪（基线 227ea8a → 修复树）

同一份 `tests/test_v111_f3_tool_fail.py`（8 例）只换被测树：

| 树 | 结果 | 关键证据 |
|---|---|---|
| 基线 `227ea8a` | **7 failed / 1 passed** | 单元级：`HandleResult(status='approval_executed', reply='已批准并真实执行：根据工具结果：共找到 2 条记录。…本次执行工具：local_exec')`（与 tester 企微回执逐字一致）；真实 Runtime 端到端：`failed["ok"] is False` 断言红（实际 `status=executed`）；partial：`KeyError: 'executed_tool_calls'` |
| 修复 `1974ac4` | **8 passed** | 失败 → `approval_failed` + 回执含 `TOOL_NOT_FOUND`/「批准 <id>」/「重试」且**不含**「已批准并真实执行」与模型收尾文本；重试 → `approval_executed`、`executed_tool_calls` 全 `ok=true`、真实命令恰执行 1 次；mixed：失败 + 已成功项移出待执行范围，重试只重放失败项；续审：失败项仍待执行；partial：`result.executed_tool_calls` 有明细 |

唯一在基线也为绿的是 Runner/Provider 级失败护栏（既有 BUG-R3-001 行为，本卡不动）。

## 4. 回归

| 范围 | 结果 |
|---|---|
| 定向回归（16 文件，真实 PG env） | **239 passed / 0 failed（53.25s）** |
| PG 全量矩阵（`scripts/test_matrix.sh postgres`） | **1582 passed / 0 failed / 8 skipped（913.02s）**；JUnit `tests=1582 failures=0 errors=0 skipped=8` |
| 与集成基线对账 | `227ea8a(1574) - new = 0 丢例`；`new - baseline = 8`（本卡新用例）；skip 集合逐条相同 |
| 契约 | 零路由改动：三份 `openapi.json` sha256 一致（`55a3d29a…`），`test_openapi_contract_sync` 2 例 PASSED，无需重导 |
| 凭据 | `leak_check.py`：6 个真值 / 0 命中 |

## 5. 行为变更与边界（如实体现在回执里）

1. **任一工具 `is_error` → `failed`**（不只是 `TOOL_NOT_FOUND`）：`local_exec` 的
   `LOCAL_EXEC_WORKDIR_INVALID`（穿越路径被拒）、`LOCAL_EXEC_TIMEOUT`/`EFFECT_OUTCOME_UNKNOWN`
   （超时、副作用未知）同样派生 `failed`。这些都是「业务写没成功」，旧实现报 `executed`
   正属同一类失真；两例既有用例（`test_workdir_traversal_is_rejected` /
   `test_timeout_kills_process_group`）随之改为断言 `failed` + 回执含错误码（副作用断言不变）。
2. **重试只重放失败的那批**：同一审批单里已成功的调用被移出 `pending_tool_calls` 并记入
   `executed_tool_calls`（`ok=true`），避免非幂等命令重复执行。
3. **失败回执不含模型收尾文本**：工具失败时模型仍会编「根据工具结果…」，那段文本不进回执；
   回执只给失败工具 + 错误码 + 已成功部分 + 重试入口。
4. **确定性失败的重试会再次失败**（如 workdir 穿越）：审批单停在 `failed` 可重试态，
   人类可拒绝或重新发起任务；这比「假成功终态」更接近事实，也没有新增自动重试。

## 6. 后续

修复后 tester 只需复跑 **F3-13（工具级失败重试）** 与 **F3-14（partial 明细）**；
F3-1~F3-12/F3-15 的状态机与回执口径未变（定向回归 + 全量矩阵覆盖）。
