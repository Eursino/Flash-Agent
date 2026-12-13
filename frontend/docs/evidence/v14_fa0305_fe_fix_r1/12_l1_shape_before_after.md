# R1-MAJOR-2 · L1/L2/L3 终态 result 形状对照（before / after）

事实源：`backend/flash-agent-backend/console/services/test_service.py:413-424`（`business_result_view`）
与 `:427-447`（`serialize` = `{**result, **business_result_view(result)}`，`_load(None) → {}`）；
L1~L3 执行路径 `runtime/test_executor.py:198-204`（`_health/_provider_check/_mcp_check`）不写任何 FA-05 字段。

## before（审查员探针，修复前树）

来源：`/opt/data/projects/flash-agent/docs/evidence/v14_fa0305_fe_review_r1/10_probe_level_fields_mock.json`
（level=health）

```json
{
  "keys": ["engine","errors","evaluation_basis","finish_reason","missing_steps",
           "model_finish_reason","model_source","passed","state","stop_reason","summary",
           "task_reason","task_status","technical_passed","test_session_id"],
  "biz": {
    "task_status": "unknown",
    "task_reason": "no_business_assertion",
    "evaluation_basis": "unverified",
    "technical_passed": true,
    "model_source": "runtime",
    "model_finish_reason": "stop"
  }
}
```

→ mock 在 **L1 health** 上伪造了后端不会产出的 6 个业务字段（`task_status` / `task_reason` /
`evaluation_basis` / `missing_steps` / `technical_passed` / `model_finish_reason`）。

## after（本卡修复后树）

来源：`docs/evidence/v14_fa0305_fe_fix_r1/10_probe_level_fields_after.json`
（探针脚本为一次性 `tests/_probe_r1_shape.test.ts`，跑完即删；落库字段取自 MSW 内存库，出参取自 `GET /tests/:id`）

| level | 落库 result 业务字段 | 出参投影（= 后端 serialize） |
| --- | --- | --- |
| health（L1） | `[]`（无） | `unknown / not_evaluated / unverified / []`，`technical_passed` 与 `model_finish_reason` 均不存在 |
| provider（L2） | `[]`（无） | 同上 |
| mcp（L3） | `[]`（无） | 同上 |

落库 result 键集（三级别一致）：
`engine, errors, finish_reason, model_source, passed, state, stop_reason, summary, test_session_id`

失败原因码分派（agent_e2e，镜像 `runtime/task_result.py::evaluate_task`）：

| 演示开关 | status | task_status | task_reason | technical_passed |
| --- | --- | --- | --- | --- |
| `simulate='timeout'` | `timed_out` | `failed` | `execution_incomplete` | `false` |
| `simulate='tool_failed'` | `failed` | `failed` | `tool_execution_failed` | `false` |
| `simulate='fail'` | `failed` | `failed` | `technical_check_failed` | `false` |

（修复前：三种失败一律 `technical_check_failed`。）

## 回归用例

`tests/v14Fa0305Fe.test.ts`
- `health/provider/mcp 终态：mock 不写业务字段，serialize 投影 unknown/not_evaluated/unverified/[] 且无 technical_passed`（it.each ×3）
- `失败原因码分派：超时 → execution_incomplete；工具失败 → tool_execution_failed`
