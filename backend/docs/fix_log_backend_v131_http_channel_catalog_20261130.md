# 工程日志 · t_98523c5e 通道工具目录纳入独立 HTTP 工具

- 日期：2026-11-30
- 分支：`v1.3.1/http-channel-catalog`（基 `origin/main` = `79e1dcb`；独立 worktree，未 push，main 仍 `32d42f4`）
- 提交：`76d871b`（修复 + 13 用例）、`b1b127f`（+1 用例）
- 证据：`docs/evidence/v131_http_channel_catalog/`

## 1. 先测后改：根因定位与偏差纠正

卡片给了一句强判断「企微通道下发给 LLM 的工具目录 Schema 没有 http_request」。我没有直接
照着改，先用真实 `create_app` + `mocks.mock_llm` 探针（`probe_e2e_schema.py`）在 `79e1dcb`
上量了一遍 LLM 真正收到的 `tools`：**已经含 `http_request`**。

原因：`runtime/service.py::_channel_runner` 把 `_local_tools(config)`（含
`build_http_tools`）的结果当 `extra_specs` 传给 `build_channel_tool_payloads`
（t_a7e0a397 引入 local_exec 时顺带带上的），所以端到端没断。

但卡片锚定的结构缺陷是真的，且更隐蔽：

1. `build_channel_tool_payloads` 自称「通道侧唯一构造入口」，却**自己不会造 HTTP 工具** ——
   正确性完全押在唯一调用方记得塞 `extra_specs` 上（模块级调用实测返回 `[]`）；
2. 写面口径分叉：`allow_write=true` 时目录无条件带 `http_request_write`，执行端
   `write_enabled=false` 时又会剔除 → 下发了模型看得见、执行必 reject 的条目；
3. `extra_specs` 同名条目没被丢弃 → 调用方自带未过闸门的定义就能把工具塞回目录。

因此本卡做的是「把同源构造下沉进模块 + 补齐写面闸门 + 封死绕过通道」，并把「端到端已含
http_request」如实写进证据（标为回归网，不冒领红→绿）。探针与结论都落在
`README.md §1`。

## 2. 改动

- `runtime/channel_tools.py`
  - `http_tool_specs(config, *, write_tools_enabled=True)`：与执行集同一 `build_http_tools`
    + 同一 `tool.is_enabled(config)`（`enabled`/`allow_write` 两面同时生效）；
  - `build_channel_tool_payloads(..., write_tools_enabled=...)` 内自带 HTTP 工具构造，
    `extra_specs` 中的 `HTTP_TOOL_NAMES` 条目丢弃（闸门不可绕过）。
- `runtime/service.py`：`_channel_runner` 传
  `write_tools_enabled=write_tools_allowed() or write_approval_required`
  —— 与 `/v1/execute` 的 `write_enabled` 同一判定，写工具默认不下发。
- 审批/审计**零新机制**：HTTP 工具沿用 `_local_tools` 的
  `audit_sink=tool_audit_writer.record` + `audit_context`，风险级沿用
  `runtime.approvals`（`http_request_write`=privileged → 每次调用挂起）。

## 3. 门禁结果

| 门禁 | 结果 | 证据 |
|---|---|---|
| 基线红 → 修复绿 | 13 例：**6 failed / 7 passed** → 14 例：**0 failed / 14 passed**（`79e1dcb` vs `b1b127f`） | `baseline_cases_79e1dcb.log` / `fixed_cases.log` |
| 单点变异 | MUT1 7 红 / MUT2 2 红 / MUT3 1 红，每条改一行后 `git checkout --` 复原 | `mut1_*.log` / `mut2_*.log` / `mut3_*.log` |
| 定向回归（10 文件，PG 环境） | **289 passed / 0 failed**（49.01s） | `targeted_regression.log` |
| 全量 PG 矩阵 | **2561 收集 / 2559 passed / 0 errors / 1 skipped / 1 failed**（1571.72s） | `postgres_matrix.xml` + `scripts/parse_junit.py` |
| 唯一红的归因 | 契约**项目级副本**漂移（`5ef05f3b…`，并行卡今日 09:46 重导出）；基线 `79e1dcb` 同红、仓库副本参数两处绿 | `contract_baseline_79e1dcb.log` / `contract_repo_copy.log` |
| 契约 md5（本分支） | 仓库副本 = 重导出 = `69798ce300af010d79151a426721ba30`（`git status docs/contracts/` 干净 → 本卡无 Schema 变更） | `README.md §6` |
| 凭据真实值 | `scanned_files=16 secret_values=6 real_value_hits=0` | `scripts/credential_scan.py` |
| 静默门禁 | `test_sec005_audit_before_after` / `test_openapi_contract_sync` 均在矩阵内（前者绿，后者仅项目级副本红） | `postgres_matrix.xml` |

## 4. 边界与遗留

- 本卡**不改** `local_exec` 的写面下发口径（既有通道语义 + 既有用例依赖），只统一 HTTP
  工具的三重闸门；两者的差异是有意的（HTTP 写工具按设计有三重闸门，local_exec 没有）。
- 端到端「LLM 见 `http_request`」在基线即为绿：本卡的价值是去掉「靠调用方兜底」的单点、
  补齐写面闸门与绕过通道，证据里如实标注，不当作红→绿。
- 项目级 `docs/contracts/openapi.json` 与前端快照按 lead 协调纪律不动，合入时由 lead 统一。

## 5. 纪律自查

- 只 `git add` 本卡路径（`runtime/channel_tools.py`、`runtime/service.py`、
  `tests/test_v131_http_channel_catalog.py`、`docs/evidence/v131_http_channel_catalog/`、
  本日志），无 `add -A` / `commit -a`；
- 未 push、未改 main；基线测量在 `cache/scratch` 的 detached worktree（`79e1dcb`）里做；
- 宿主机临时 worktree 用后即删（见完成摘要）。
