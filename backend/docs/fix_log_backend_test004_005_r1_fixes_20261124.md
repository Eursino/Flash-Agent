# TEST-004/005 复审 r1 修复说明（BLOCKER-1 / MAJOR-2·3·4 / 安全 MINOR-5·6·7）

| 项 | 值 |
|---|---|
| 修复卡片 | `t_e29b0ae3`（被审提交 `669e1dd`，审查卡 `t_a2d0e413`） |
| 审查报告 | `/opt/data/projects/flash-agent/docs/code_review_report_test004_005_r1.md`（approved=false，23 探针） |
| 仓库 / 提交 | `backend/flash-agent-backend`，本地 `f39a4a3`（未 push） |
| 范围 | `shared/protocols/test_cases.py`、`console/services/test_case_service.py`、`runtime/case_runner.py`、`console/api/routes/test_cases.py`、`console/services/test_report_service.py`、`tests/test_test_cases_reports.py`、`tests/probe_e29b0ae3.py` |
| 全量 pytest | **896 passed / 16 failed / 1 skipped**（415.8s，隔离 worktree @ `f39a4a3`）；16 条失败在父提交 `09b7260` **同一集合复现** → 非本卡回归（见 §7） |

---

## 1. BLOCKER-1：用例快照丢语义字段（真实下发路径 5/7 → **7/7**）

**根因**：`test_case_service.attach_case_request` 手写了一份快照白名单，漏了 `context`、
`runner_overrides`（以及 `description`）。Runtime 的用例执行器会消费这些字段：
`short_context` 没有 `context` 就没有任何裁剪 → `context_fitted` 必然失败；
`disconnect_recovery` 没有 `runner_overrides.max_recovery_calls=1` → 恢复预算为 0 →
`provider_error`。

**修复**：快照字段集合**单点定义**在协议里（`CASE_SNAPSHOT_FIELDS`），Console 侧
直接 `cases_proto.case_snapshot(case)`，不再维护第二份白名单；嵌套值深拷贝，与事实源
解耦。

```python
# shared/protocols/test_cases.py
CASE_SNAPSHOT_FIELDS = (
    "id", "name", "requirement", "description", "level", "mode", "scenario",
    "prompt", "tool_policy", "timeout_seconds", "tools", "expectations",
    "context", "runner_overrides", "tool_backend",
)
```

**防复发断言**（`test_snapshot_covers_every_case_semantic_field`）：对 7 个用例断言
「用例定义里的键 ⊆ 快照字段」+ 深拷贝隔离 + 执行器消费字段集合 ⊆ 快照字段 —— 下次
新增用例字段忘了同步，测试立刻红。

**效果断言**（`test_all_seven_cases_pass_on_control_plane_dispatch_path`，走
`POST /runtimes/{id}/tests/cases/{cid}` 建 Job → `ControlPlane._collect_tests()` 逐字段
下发形状 → `RuntimeTestExecutor.run()` 真执行）：

```
PROBE snapshot_path_case: no_tool_qa           passed=true  state=completed/completed assertions=4/4
PROBE snapshot_path_case: single_mcp_read      passed=true  state=completed/completed assertions=5/5 tool_rounds=1
PROBE snapshot_path_case: parallel_read_mcp    passed=true  state=completed/completed assertions=6/6 tool_rounds=1
PROBE snapshot_path_case: tool_timeout         passed=true  state=timeout/timeout     assertions=5/5 total_ms=2002
PROBE snapshot_path_case: bad_json             passed=true  state=failed/provider_error assertions=5/5
PROBE snapshot_path_case: short_context        passed=true  state=completed/completed assertions=4/4
PROBE snapshot_path_case: disconnect_recovery  passed=true  state=completed/completed assertions=4/4 recovery=1
PROBE snapshot_path_summary: passed=7/7 failed=[]
```

---

## 2. MAJOR-2：配了 MCP 端点后夹具用例被真实 MCP 取代（不确定性）

**根因**：`case_runner._build_handlers` 用 `if mcp_url:` 全量改道 MCP，而生产
`RuntimeTestExecutor(store, mcp_url=config.mcp_url)` 恒传入 —— 只要部署接了工具面
（`FA_MOCK_MCP_URL`，即正常生产形态），3 个工具类用例全部假失败、「工具超时」彻底失效。

**修复**：工具来源由**用例定义**决定，不由环境决定。

- 新增用例字段 `tool_backend`：`fixture`（默认）/ `mcp`（显式声明）；
- `fixture` 用例**永远**走本地只读夹具，即使 `mcp_url` 非空（`_ToolPlan.mcp_url` 置空，
  连 `McpHttpClient` 都不构造）；
- `mcp` 用例在未配置端点时**结构化失败**（`CaseExecutionError`），不静默降级 ——
  否则报告里的 `tool_source` 会骗人；
- `tool_source` / `tool_backend` / `blocked_tools` 随结果回传并落库，报告可见。

**效果断言**（`test_fixture_cases_ignore_configured_mcp_endpoint`，monkeypatch 让
`McpHttpClient` 构造即抛错）：

```
PROBE case_with_mcp: single_mcp_read    passed=true  tool_source=local_fixture state=completed total_ms=1
PROBE case_with_mcp: parallel_read_mcp  passed=true  tool_source=local_fixture state=completed total_ms=1
PROBE case_with_mcp: tool_timeout       passed=true  tool_source=local_fixture state=timeout   total_ms=2003
```

---

## 3. MAJOR-3：用例执行绕过 `tools.allowed` + MCP 第二层允许列表头缺失（安全）

**修复**：用例执行接入**与生产同一授权口径**（`runtime/case_runner._plan_tools`）。

| `tools.allowed` | 夹具用例（`fixture`） | 真实 MCP 用例（`mcp`） |
|---|---|---|
| 键缺失 / `None` | 不做工具级限制 | 不做工具级限制 |
| 非空列表 | 用例工具必须在白名单内，否则**不下发/不执行** | 同左 |
| 空列表 `[]`（控制台默认「未配置任何工具」） | 按 Runtime 内建只读夹具放行（进程内固定返回、不建 MCP 客户端、无外部面；否则默认部署下 3 个工具类用例永远判红） | **全禁**：一个外部调用都不发 |

- `denied` 一律生效（夹具不能绕过硬性拒绝）；
- 白名单外工具**不进模型 Schema、不建 handler**，`ToolSelector(authorized=获准集合)`
  在执行期再校验一次（不会退化成「不限制」）；
- 真实 MCP 通道构造 `McpHttpClient(..., allowed_tools={本用例获准的工具名})` →
  下发 `X-MCP-Allowed-Tools`（最窄集合）作为 MCP 侧第二层防线；
- 被挡下的工具 + 原因写进 `result_json.case.blocked_tools`，并在 `errors` 里给出
  「用例工具未获授权，未下发/未执行: …」，避免被误读成引擎回归。

**效果断言**：

```
# test_case_tools_outside_allowlist_are_not_dispatched（allowed=["some_other_tool"]）
PROBE allowlist_bypass: passed=false tools_used=[] blocked=[{'name':'search_docs','reason':'not_authorized'}]

# test_mcp_case_sends_narrow_allowed_tools_header
PROBE mcp_headers: has_allowed_header=True value=search_docs

# test_mcp_case_with_empty_allowlist_sends_no_external_call（allowed=[] + tool_backend=mcp）
McpHttpClient 构造即抛错（断言无外部调用）→ passed=false, blocked_tools=[not_authorized]
```

---

## 4. MAJOR-4：按用例过滤导出被窗口截断（有数据却 404）

**根因**：`_select_runs` 取最近 `limit*5` 条再在 Python 里过滤 `case_id`（该字段只存在
`request_json`，无独立列）。其它 Job 一多，窗口内就没有目标用例 → 假 404。

**修复**：不再用启发式窗口 —— 逐页扫描（页大小 `max(limit*5, 50)`，`created_at DESC,
id DESC` 保证游标稳定）直到凑满 `limit` 或行数耗尽；扫描量通过响应头 `X-Export-Scanned`
与审计 `scanned_jobs` **如实回报**。

**效果断言**（`test_export_case_filter_paginates_past_window`：1 条用例 Job + 之后 60 条
普通 Job，`case_id=no_tool_qa&limit=1`）：

```
PROBE filtered_export: status=200 scanned=61 runs=['6b257a56-…']   # 旧实现 → 404 TEST_REPORT_EMPTY
```

---

## 5. 安全 MINOR-5：策略外的常见 token 形态原样导出

**修复**：值级脱敏补 5 类真实泄露里最常见的形态（仍在「值级 → 导出前断言」两层结构内）：

| 样式名 | 形态 |
|---|---|
| `github_token` | `gh[pousr]_…`（PAT / App token） |
| `github_fine_grained_pat` | `github_pat_…` |
| `slack_token` | `xox[abprs]-…` |
| `aws_access_key_id` | `AKIA…` / `ASIA…` |
| `google_api_key` | `AIza…`（35 位） |
| `hex_secret_32` | 裸 32 位 hex 密钥（64 位 sha256 配置指纹不受影响：长串中间无词边界） |

**效果断言**（`test_export_redacts_out_of_policy_token_formats`，注入到 `result.errors`）：

```
PROBE uncovered_token_formats: present={github_pat:False, aws_akid:False, hex32:False} their_scan=0
# 且 redaction.patterns 里能看到 github_token / aws_access_key_id / hex_secret_32 命中计数
```

---

## 6. 安全 MINOR-6 / MINOR-7

**MINOR-6（键名命中即整份 500 → 值级脱敏该键）**：`redact_value` 对**键名**也做凭据
样式扫描；命中时只把该键改名 `[REDACTED_KEY]` 并整值替换（同名键自动加序号），其余参数
照常导出，不再让一个 Job 把该 Runtime 的所有报告永久打成 500。

```
PROBE sensitive_key_name: status=200 key_echo=False      # 旧实现 → 500 REPORT_REDACTION_FAILED
```

**MINOR-7（GET 导出写库 / C-02）**：导出审计改走**独立写事务**（`session_factory()`
新会话 + `BEGIN IMMEDIATE` 先于任何 SELECT，和 middleware 的 `last_seen_at` 同一写法），
请求会话保持 DEFERRED 只读；失败路径不再 `db.commit()`。审计失败只告警，不影响导出。

```
PROBE read_only_export: status=200 write_warnings=[]      # deps 的 C-02 护栏无告警
# 审计仍落库：test.report.export / outcome=success（独立会话提交）
```

**MINOR-8（顺手修）**：`parameters()` 增加 `run_id`，Markdown「参数」表的 Job 列不再填
`runtime_id`，可把参数对回具体 Job。

---

## 7. 全量回归（如实）

```bash
# 隔离 worktree @ f39a4a3（干净快照），主仓解释器 + PYTHONPATH
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts="" --junitxml=/tmp/mine_junit.xml
# → 896 passed / 16 failed / 1 skipped in 415.80s

# 终态 @ b99dcea（再跑一次，含 blocked_tools 上限硬化提交）
# → 895 passed / 17 failed / 1 skipped in 552.68s
#   多出的那 1 条是 test_openapi_contract_sync[项目级副本
#   /opt/data/projects/flash-agent/docs/contracts/openapi.json]：该文件 09:37 被**并行卡**
#   改写（407374B vs 仓库副本 383508B，md5 不同），本卡未改该文件；仓库内副本（同一测试的
#   另一个参数）通过（日志 `.F`：前者 pass、后者 fail）。
```

16 条失败**全部**在父提交 `09b7260`（本卡改动之前）以**同一集合**复现（已 diff 比对
失败集合 `IDENTICAL_FAILURE_SETS`）：

```
test_bug_r3_001_provider_failure     × 1
test_fr012_no_duplicate_write        × 4
test_fr013_dry_run_compare           × 4
test_m08_m11_contract                × 1
test_rt001_startup_schema            × 5
test_wecom_runtime_wiring            × 1
```

结论：本卡**未引入**任何回归；上述 16 条属既有失败（与本卡文件无交集）。

> 说明：在**共享工作树**里跑全量时，`test_openapi_contract_sync` 会因并行卡未提交的
> `docs/contracts/openapi.json` 重写（删了 `/runtime-filter-options`、`/runtime-tags`
> 等路径）而红 —— 该文件本卡未改动；隔离 worktree @ `f39a4a3` 上
> `tests/test_openapi_contract_sync.py` **2 passed**（仓库副本 + 项目级副本两个参数）。
> 本卡新增的 `X-Export-Scanned` 是响应头，不进 OpenAPI 契约。

---

## 8. 复审探针（独立取证）

`tests/probe_e29b0ae3.py`（命名不是 `test_*.py`，pytest 默认不收集；凭据字面量运行时
随机拼出）：

```bash
.venv/bin/python -m pytest tests/probe_e29b0ae3.py -s -q -p no:cacheprovider | grep PROBE
# 4 passed —— 输出见 §1/§2/§3/§4/§5/§6 的 PROBE 行
```

## 9. 契约（供复审复核）

1. 用例快照 = `CASE_SNAPSHOT_FIELDS`（协议单点）；用例定义新增字段必须同步并有断言。
2. 用例工具来源 = 用例 `tool_backend`，环境不再决定；`mcp` 缺端点 → 结构化失败。
3. 用例工具授权 = `tools.allowed`（三态见 §3 表）+ `denied`；`blocked_tools` 可解释。
4. `GET` 导出只读（审计走独立事务）；按用例过滤逐页扫描，扫描量如实回报。
5. 脱敏：键级 → 值级（含 §5 新增形态）→ 键名级 → 导出前断言；策略外命中一律拒绝导出。
