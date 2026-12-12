# v1.3.1 HTTP-CHANNEL-CATALOG 证据包（t_98523c5e）

**卡片**：通道工具目录纳入独立 HTTP 工具（修下发缺口）
**分支**：`v1.3.1/http-channel-catalog`（基 `origin/main` = `79e1dcb`，未 push、main 未动）
**代码 commit**：`76d871b`（运行时修复 + 13 用例）、`b1b127f`（+1 用例：调用方 spec 不能绕过写面闸门）

---

## 1. 缺陷与实测基线（先说清楚测到什么）

卡片根因锚点：`runtime/channel_tools.py:97` 只用 `registered_tool_specs(config)` +
调用方 `extra_specs`，而 HTTP 工具是 `build_http_tools()` **动态构建**、从未进 `_REGISTRY`。

实测（本机真实 `create_app` + `mocks.mock_llm`，探针 `probe_e2e_schema.py`，基线 `79e1dcb`）：

| 配置 | 通道下发给 LLM 的 tools（基线实测） |
|---|---|
| `tools.http_request.enabled=true` | `["http_request", "local_exec"]` |
| `enabled=false` | `["local_exec"]` |
| `enabled=true, allow_write=true` | `["http_request", "http_request_write", "local_exec"]` |
| `enabled=true, tools.allowed=["local_exec"]` | `["local_exec"]` |

**结论（如实）**：`79e1dcb` 上通道**端到端** Schema 已含 `http_request` —— 因为
`runtime/service.py::_channel_runner` 把 `_local_tools(config)` 的结果当作 `extra_specs`
塞进去了（t_a7e0a397 的 local_exec 改动顺带带上了 HTTP 工具）。缺陷成立的层面是：

1. **该模块自身不具备同源构造能力**：`build_channel_tool_payloads(config)`（文档写明它是
   「通道侧唯一工具构造入口」）不带 `extra_specs` 时**一个 HTTP 工具都没有** ——
   任何新增调用方、任何 `extra_specs` 拼装失误都会立刻复现「配了但看不见」。本卡把构造
   下沉进模块，彻底去掉这个单点。
2. **写面闸门口径分叉**：`allow_write=true` 时目录**无条件**带 `http_request_write`，
   而 `/v1/execute` 的 `write_enabled=false`（通道关审批 + 无 `FA_ALLOW_WRITE_TOOLS`）
   会把写工具从 Schema 剔除 —— 下发了模型看得见、执行端必然拒绝的条目。
3. **调用方 spec 可绕过开关**：`extra_specs` 里的同名条目未被丢弃，调用方自带一份未过
   `enabled`/`allow_write` 判定的定义即可把工具塞进目录。

## 2. 修复点

| 文件 | 改动 |
|---|---|
| `runtime/channel_tools.py` | 新增 `http_tool_specs(config, write_tools_enabled=)`：用**执行集同一个** `build_http_tools(config)` + 同一个 `tool.is_enabled(config)` 谓词产出 Schema；`build_channel_tool_payloads` 内自带构造；`extra_specs` 中 `HTTP_TOOL_NAMES` 同名条目**丢弃**（闸门不可绕过）；新增 `write_tools_enabled` 参数（写面可达性） |
| `runtime/service.py` | `_channel_runner` 传 `write_tools_enabled=write_tools_allowed() or write_approval_required`（与 `/v1/execute` 的 `write_enabled` 同一判定） |
| `tests/test_v131_http_channel_catalog.py` | 14 条：目录自带构造 / LLM 真实 Schema / `enabled` 双向 / 写工具三重闸门 / 调用方不能绕过 / 通道侧审计落盘 / privileged 每次审批 / 每 app 隔离 / 每 run 新建实例 |

审批与审计**不新造机制**：HTTP 工具仍走 `runtime/service.py::_local_tools` 的
`audit_sink=tool_audit_writer.record` + `audit_context`（runtime_id/session_key/approval_id），
风险级仍由 `runtime.approvals` 驱动 `ToolApprovalPolicy`（`http_request_write` = privileged）。

## 3. 证伪（基线红 → 修复绿，真实执行）

基线替身 = `79e1dcb` + 把 `http_tool_specs` 降级成 `return []`（复刻修复前行为，否则新函数
不存在会让整文件 collection ERROR，而不是逐条红）。

> **口径修正（审查 R1 MINOR-3）**：为了让用例能跑，该基线替身**还补了
> `write_tools_enabled` 形参**。因此 `baseline_cases_79e1dcb.log` 的 6 红里，有 **2 条是
> 签名错**（`TypeError: build_channel_tool_payloads() got an unexpected keyword argument
> 'write_tools_enabled'`，基线根本没有该参数），**不是行为红**：
> `test_write_tool_gate_matches_execution_set`、`test_env_write_switch_cannot_bypass_allow_write`。
> 按「新 API 形状 + 旧构造」（既不构造模块级 HTTP spec、也忽略写面闸门、且保留调用方同名
> HTTP spec）做**行为化基线**实测 **7 红**，多出 `test_caller_http_specs_cannot_bypass_gate`
> ——审查方 R1 独立复跑同结论（本卡的修复方向与「红→绿」结论不受影响，只是红数口径要写准）。

```
python -m pytest -o addopts="" tests/test_v131_http_channel_catalog.py
基线 79e1dcb : tests=13 failures=6  passed=7      (baseline_cases_79e1dcb.log；含 2 条签名错)
行为化基线   : tests=14 failures=7  passed=7      （新 API 形状 + 旧构造，审查方复跑）
修复 b1b127f : tests=14 failures=0  passed=14     (fixed_cases.log)
```

基线 6 红（逐条，含上述 2 条签名错）：

| 用例 | 基线现象 |
|---|---|
| `test_module_catalog_includes_http_request_when_enabled` | 目录 == `[]`（无 HTTP 工具） |
| `test_module_catalog_write_tool_follows_allow_write` | `allow_write=true` 仍无写工具 |
| `test_write_tool_gate_matches_execution_set` | 写面闸门不存在（`write_tools_enabled=False` 无效） |
| `test_env_write_switch_cannot_bypass_allow_write` | 无 `allow_write` 时 `http_tool_specs` 不存在 |
| `test_http_tools_respect_allowed_and_denied` | `allowed/denied` 对 HTTP 工具无从生效 |
| `test_module_level_no_registry_dependency` | `http_tool_specs` 不存在 |

端到端「LLM 真实 Schema 含 `http_request`」两轮都绿（见 §1 的实测原因）——本包把它如实
标注为**回归网**而非红→绿证据，不冒领。

### 单点变异（每条改一行，跑完 `git checkout --`）

| 变异 | 结果 | 日志 |
|---|---|---|
| MUT1 `http_tool_specs` 直接 `return []` | **7 failed** / 7 passed | `mut1_no_module_http_specs.log` |
| MUT2 写面闸门条件恒 False（忽略 `write_tools_enabled`） | **2 failed** / 12 passed | `mut2_ignore_write_gate.log` |
| MUT3 不丢弃调用方同名 HTTP spec | **1 failed** / 13 passed | `mut3_keep_caller_http_specs.log` |

（MUT2 只有模块级两条用例变红：e2e 侧 `/v1/execute` 会自己剔除写工具，故 LLM Schema 看不出
差异 —— 这正是「目录与执行集口径分叉」只能靠目录级断言守住的原因。）

## 4. 定向回归（PG 环境，10 文件）

```
FA_TEST_PG_URL=... FA_SECRET_DIR=... pytest -o addopts="" tests/test_aud006007_review_r2.py
  tests/test_v12_w12_http_write_budget.py tests/test_v12_w13_http_config_gate.py
  tests/test_v12_w14_tool_audit.py tests/test_local_exec_skill_workspace.py
  tests/test_skill_exec_b1_major_fixes.py tests/test_v131_f3_card.py
  tests/test_profile_injection.py tests/test_v111_f3_tool_fail.py
  tests/test_audit_tool_chain_approval.py
→ 289 passed, 0 failed (49.01s)      (targeted_regression.log)
```

## 5. 全量 PG 矩阵

```
PYTHON=<venv>/bin/python FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN=<wt>/docs/evidence/v11_w3_4/scripts/shim/* \
JUNIT_DIR=<wt>/docs/evidence/v131_http_channel_catalog scripts/test_matrix.sh postgres
```

| 指标 | 值 |
|---|---|
| commit | `b1b127f` |
| tests | **2561** |
| passed | **2559** |
| failures | **1** |
| errors | **0** |
| skipped | 1 |
| elapsed | 1571.72s（26:11） |
| junit | `postgres_matrix.xml`（`scripts/parse_junit.py` 复核） |

**唯一红 = 契约项目级副本漂移，不是本卡回归**：
`tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec
[/opt/data/projects/flash-agent/docs/contracts/openapi.json]`。归因三证：

1. 同一用例在基线 commit `79e1dcb` 上**同红**（`contract_baseline_79e1dcb.log`：
   `1 failed, 1 passed`，红的是同一个项目级参数）；
2. 仓库副本参数两处都绿（`contract_repo_copy.log`）；
3. 本卡分支 `docs/contracts/openapi.json` md5 = `69798ce300af010d79151a426721ba30`，
   与重导出的临时文件**完全一致**（`scripts/export_openapi.py --output <scratch>` → 同 md5），
   `git status docs/contracts/` 干净 —— 本卡没改任何路由/Schema。
   项目级副本 md5 `5ef05f3b4c8754ff8b73ceb9e9dcf3af`（mtime 今日 09:46）来自并行卡重导出；
   按 lead 协调纪律 ④，合入时由 lead 统一处理。

## 6. 契约 md5（本卡分支）

| 副本 | md5 |
|---|---|
| `backend/flash-agent-backend/docs/contracts/openapi.json`（本分支，跟踪文件，未改） | `69798ce300af010d79151a426721ba30` |
| 重导出临时件（scratch，`export_openapi.py`，112 paths） | `69798ce300af010d79151a426721ba30` |
| 项目级 `/opt/data/projects/flash-agent/docs/contracts/openapi.json` | `5ef05f3b4c8754ff8b73ceb9e9dcf3af`（并行卡产物，非本卡） |
| 前端快照 `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json` | `c1dc74338eebcab3f72680696a012cc5`（无 Schema 变化，不动） |

## 7. 凭据真实值扫描

```
python docs/evidence/v131_http_channel_catalog/scripts/credential_scan.py
→ scanned_files=16 secret_values=6 real_value_hits=0
```

## 8. 复跑

```bash
cd /opt/data/projects/flash-agent/.worktrees/t_98523c5e
PYTHONPATH=$PWD <主仓>/.venv/bin/python -m pytest -o addopts="" tests/test_v131_http_channel_catalog.py
# 基线复现：把 http_tool_specs 降级成 return [] 后同命令（见 baseline_cases_79e1dcb.log）
```
