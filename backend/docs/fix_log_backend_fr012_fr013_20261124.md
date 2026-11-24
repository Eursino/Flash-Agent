# 修复日志：FR-013 Dry Run / Native 对比 + FR-012 不重复写真机证据

卡号：`t_e3c244e3`（backend_dev）｜时间：2026-11-24｜提交：`4d80395`（本地，未 push）

对应审计缺口：**G-15**（FR-013 Dry Run / Native 对比未实现）、**G-16**（写工具 Mock
替代无效果证据）、**G-14**（FR-012 取消/超时不重复写无真机证据）。

---

## 1. 交付内容

### 1.1 Dry Run（FR-013 前半）

| 位置 | 行为 |
|---|---|
| `runtime/dry_run.py`（新） | `DryRunToolExecutor`：**写工具**命中即返回确定性 mock（`dry_run=true` / `side_effects=suppressed`），不路由到 MCP/本地执行器；**只读工具**原样直通真实执行；`summarize_tool_results` 从结果回放缓算 mock/real 计数 |
| `runtime/service.py` | `ExecuteRequest.dry_run`；Dry Run 下 ① 写工具进 Schema（让模型"计划写入"可见）② `write_tools=()` 不进效果账本 ③ 不下发 `X-MCP-Write-Approval` ④ 风险级审批不挂起（没有真实写入可审批）；结果 `metadata.dry_run=true` + `dry_run_summary` |
| `runtime/config_store.py` | `record_execution(dry_run=...)`：遥测样本带 `dry_run` 标记，演练流量不会被当成生产效应 |
| 测试中心 | `TestCreate.dry_run` → `fa_test_runs.request_json` → 控制消息 → `RuntimeTestExecutor`（写工具 mock、`metrics.dry_run`、`result.dry_run_summary`） |

### 1.2 flash vs native 对比（FR-013 后半）

- `runtime/comparison.py`（新）：同一 `RunRequest` 逐引擎执行，`allow_fallback=False`
  （**绝不**用 flash 成绩冒充 native），输出每引擎 `model_calls / tool_rounds /
  tool_exec_ms / elapsed_ms / tools_used / 结果 sha256_12`、以 flash 为基线的
  `differences`（调用数/轮次/延迟差、结果与工具集是否一致）、`degraded`（不可用原因）。
- `POST /v1/compare`（Runtime，内部令牌）：默认 `dry_run=true` —— 对比要跑两遍，
  真实写会被业务系统执行两次（账本按 call id 记账，两次模型 call id 不同即两次新写）。
- 测试中心 `compare_engines`（`flash`/`native`，未知引擎 API 边界 400，不静默丢弃）。
- native 不可用的**如实降级**在本机真实取证：nanobot 已安装但适配层缺工具注册，
  报 `AttributeError: 'NoneType' object has no attribute 'get_definitions'`，对比结果里
  `native.available=true / state=null / model_calls=null`，
  `degraded=[{"engine":"native","reason":"native 执行异常：AttributeError: ..."}]`。

### 1.3 FR-012 不重复写：修掉一个实测缺陷 + 真机证据

**缺陷（本轮实测发现）**：MCP 写请求在 HTTP 层超时（`MCP_ERROR`）时，`GuardedToolExecutor`
把这条写当成「明确失败」，从效果账本**删除**条目并允许重试 → 业务系统真的写了第二笔。
修复（`runtime/effects.py`）：只有「请求根本没进业务逻辑」的错误码
（`TOOL_NOT_FOUND` / `TOOL_NOT_AUTHORIZED` / `WRITE_APPROVAL_REQUIRED`）才允许重试；
`MCP_ERROR` / `TOOL_EXECUTION_FAILED` / 未知错误码一律记 `unknown` 并禁止自动重试。
回归用例 `test_transport_error_on_write_is_unknown_not_failed`。

---

## 2. 效果级测试（断言真实行为）

| 文件 | 用例 | 关键断言 |
|---|---|---|
| `tests/test_fr013_dry_run_compare.py` | 7 | Dry Run 写工具 **MCP 侧 0 写、工单表为空**、`effects.json` 无条目；只读工具真实命中 MCP（`real_read_calls=1`）；非 Dry Run 对照组挂在审批（证明"没写"是 mock 拦的不是审批挡的）；`/v1/compare` 两引擎各跑一遍且 flash 计数为实测值；native 不可用时 `model_calls=null` + 具体原因 |
| `tests/test_fr012_no_duplicate_write.py` | 5 | 成功重放业务写 1 次；**超时**→ 账本 unknown、重试被拒、业务写 1 次；**客户端取消**→ 同上；**子进程 SIGKILL 崩溃**→ 重启后同 call_id 被拒、业务写 1 次；传输超时不删账本 |
| `tests/test_fr013_test_center.py` | 4 | API 契约（202/幂等重放/未知引擎 400）、控制面下发字段、Runtime 侧 Dry Run 无业务写、对比结果写入 `result.comparison` |

---

## 3. 真机证据（3 个独立进程 + SIGKILL）

脚本：`scripts/evidence/fr012_fr013_evidence.py`（产物 `docs/evidence/fr012_fr013/evidence.json`）

进程：`uvicorn mocks.mock_llm:app` / `uvicorn mocks.mock_mcp:app` / `uvicorn runtime.service:app`
各自独立；业务写次数从 mock-mcp 进程的 `/__mock/stats`（`started` = 延迟前登记）读回。

| 场景 | 结果 |
|---|---|
| `dry_run` | `mocked_write_calls=1`、MCP `create_attempts=0`、tickets=[]；只读 `real_read_calls=1` 且 MCP 有真实 `search_docs` |
| `compare` | flash `model_calls=2 / tool_rounds=1 / elapsed_ms=31`；native `degraded`（AttributeError 具体原因）；`differences.native.comparable=false` |
| `success_replay` | 两次执行 `create_attempts=1`，tickets 1 张（账本回放口径） |
| `timeout` | 首次 `state=timeout`、账本 `status=unknown/EFFECT_OUTCOME_UNKNOWN`；重试 `EFFECT_OUTCOME_UNKNOWN`；`create_attempts=1`、tickets 1 |
| `cancel` | 客户端 `ReadTimeout` 断开；账本 `started`（后由服务端完成写变为 `succeeded`）；重试被拒；`create_attempts=1`、tickets 1 |
| `crash` | SIGKILL 时账本 `started`（无终态）；重启后同 call_id `EFFECT_OUTCOME_UNKNOWN`；`create_attempts=1`、tickets 1 |

---

## 4. 全量测试

`.venv/bin/python -m pytest -o addopts=""` → **837 passed, 1 skipped**（472s，
日志 `docs/evidence/fr012_fr013/full_pytest.log`）。

## 5. 已知未提交 / 需注意

1. `runtime/test_executor.py` 含本卡改动（Dry Run / compare_engines 接线、`record_execution(dry_run=)`），
   但同文件被并行卡 `t_664aea27`（TEST-004 预置用例，新增 `runtime/case_runner.py` 仍未跟踪）
   修改；整体提交会把他人半成品带进本卡并让 HEAD 导入失败，故本卡未提交该文件，
   当前共享工作树已包含并在全量测试中通过。
2. `docs/contracts/openapi.json`（仓库 + 项目级副本）在并行卡再生后与工作树一致；
   本卡未提交该产物以避免打包他人的路由改动。**HEAD 上 contract 同步测试会失败**
   （与本卡无关：改动前实测已有 `/api/v1/runner-policy/publish` 漂移；收尾复测时的漂移
   来源是并行卡的 `/api/v1/confirmations` 新路由与 secrets/mcp-servers 变更），
   待并行卡收敛后统一 `scripts/export_openapi.py` 重导。
3. 审计矩阵 `docs/requirements_coverage_audit.md` 由补证/审计卡维护，本卡未改动；
   建议据本日志把 G-14/G-15/G-16 转入「待补证复核」。
