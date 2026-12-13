# FA-02 归档 replay 与 FA-03 HEAD 的逐字段归因

- 任务：`t_7a48ff3f`
- 当前实现 HEAD：`332f10047f987650d424448eec7cfde6efb8f201`（`v1.4/fa03-equiv-l4`）
- 比较器：`scripts/probes/fa02_compare_equivalence.py`
- before：`backend/flash-agent-backend/docs/evidence/v14_fa02_fix_r2/replay_after.json`（FA-04 合入前归档）
- after：`docs/evidence/v14_fa03_equiv_l4/fa02_replay_after_fa03.json`（本次在 FA-03 HEAD 重放生成并从库外 scratch 归档；SHA-256 `72972d2083125538665cf99c2ec45b48b315d255e54933830b954c0e7d3d4d24`）
- FA-04 权威变更面：`backend/flash-agent-backend/docs/evidence/v14_fa04_termination/change.diff`

## 总结论

`request_diff_count=0`：4 个场景的 Provider 请求逐字段一致（`direct_default` 1 轮、`direct_zero_budget` 1 轮、`wecom_complex` 3 轮、`wecom_fast_tool` 2 轮），RPC 方法与 ERP 调用序列也一致。

`result_diff_count=6` 全部由 FA-04 已合入的终止语义变更解释，没有发现 FA-03 回归。比较器因结果字段变化返回 `passed=false` 是预期的“归档基线已过期”信号，不是功能失败。

## 6 处结果差异逐项归因

| # | 场景 / 字段 | before → after | FA-04 变更依据 | 结论 |
|---|---|---|---|---|
| 1 | `direct_default` / `result/metadata/model_finish_reasons` | 缺失 → `["stop"]` | `runtime/trace.py` 新增 `model_finish_reasons` 与 `record_model_finish_reason()`；`runtime/flash_runner.py` 在真实模型请求后记录原始结束原因，并写入 `RunResult.metadata`（`change.diff` 182-185、192-208、298-308 行）。 | 合法新增诊断字段 |
| 2 | `direct_default` / `result/model_finish_reason` | 缺失 → `"stop"` | `runtime/types.py` 为 `RunResult` 新增 `model_finish_reason`，`to_dict()` 显式输出；`runtime/flash_runner.py` 取最后一次原始结束原因（`change.diff` 192-208、333-347 行）。 | 合法新增结果字段 |
| 3 | `direct_zero_budget` / `result/budget/tool_rounds_limit` | `4` → `0` | `runtime/conversation_builder.resolve_effective_budget()` 从 `explicit or configured` 改为仅在 `explicit is None` 时采用默认值，显式 `0` 成为权威值（`change.diff` 23-27 行）。 | FA-04 显式零预算修复 |
| 4 | `direct_zero_budget` / `result/metadata/model_finish_reasons` | 缺失 → `["stop"]` | 同第 1 项：FA-04 新增逐请求原始结束原因列表（`change.diff` 182-185、192-208、298-308 行）。 | 合法新增诊断字段 |
| 5 | `direct_zero_budget` / `result/metadata/policy/max_tool_rounds` | `4` → `0` | `runtime/modes.resolve_policy()` 的 `clamp()` 保留 `0`，并在模型或工具轮次为 0 时关闭工具（`change.diff` 216-233 行）；策略元数据随之从 4 变为 0。 | FA-04 显式零预算修复 |
| 6 | `direct_zero_budget` / `result/model_finish_reason` | 缺失 → `"stop"` | 同第 2 项：FA-04 为 `RunResult` 新增原始结束原因字段（`change.diff` 192-208、333-347 行）。 | 合法新增结果字段 |

## 边界核对

- `direct_zero_budget` 场景传入的是 `max_tool_rounds=0`，不是 `max_model_calls=0`；因此仍允许 1 次直接模型回复，`state=completed`、`stop_reason=completed`、`succeeded=true` 均未变化。
- 两个企微场景（`wecom_complex`、`wecom_fast_tool`）结果差异为 0，进一步说明工具链与消息装配未回归。
- 6 处差异中没有请求参数、工具名、消息角色、预算之外的执行结果或 ERP 调用变化；无需修改 FA-03 产品代码。
