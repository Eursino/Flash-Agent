# v1.2 W1-2 证据包：F2 http_request_write + 风险级/门控/预算/DryRun

- 卡片：`t_3d0db955`（[v1.2][W1-2] F2 工具注册风险级+写工具+预算DryRun）
- 分支 / 提交：`v1.2/w1-1-http-tool`，代码+用例 `1a7deb2`（基线 `8582e81`）
- 设计依据：`docs/design/v1.2/02_http_tool.md` §4.1/§4.2/§6/§12.2；`00_index.md` D2
- 工程日志：`docs/fix_log_backend_v12_w1_2_20261127.md`
- 复跑入口：`scripts/replay.sh`（`green|baseline|mut1..mut5|contract|matrix|leak`）

## 1. 结论

| 门禁 | 结果 | 证据文件 |
|---|---|---|
| 新证伪用例 | **39 passed** | `new_tests_green.log` / `new_tests_green.xml` |
| 基线（`8582e81` 原样拷入用例） | **1 collection error**（`ImportError: cannot import name 'ALLOW_WRITE_CONFIG_KEY'`） | `baseline_absent.log` |
| 变异 1：写工具风险级降成只读 | **2 failed** | `mut1_risk.log` |
| 变异 2：去掉 `allow_write` 门控 | **6 failed** | `mut2_gate.log` |
| 变异 3：预算占号永远成功 | **4 failed** | `mut3_budget.log` |
| 变异 4：写工具不发 body | **3 failed** | `mut4_body.log` |
| 变异 5：重定向不降级方法/不丢 body | **1 failed** | `mut5_redirect.log` |
| 契约同步 + SEC-005 静态门禁 | **8 passed / 2 skipped**（未改路由 → 项目级副本按既有逻辑 skip；本卡无 `record_audit` 调用点） | `contract_sec005.log` |
| PG 全量矩阵 | **1796 例 / 0 failed / 0 errors / 9 skipped**（951.81s）；本卡 +39 例无丢例 | `pg_matrix.log` / `postgres_matrix.xml` / `pg_matrix_summary.txt` |
| 凭据扫描 | `secret_values=6` / `hits=0` / **verdict=NONE** | `leak_check.log` |

## 2. 用例 ↔ 要求对照（`tests/test_v12_w12_http_write_budget.py`，39 例）

| 卡片要求 | 用例 |
|---|---|
| 读/写 schema 一致 | `test_read_and_write_schemas_are_isomorphic`（url/headers/timeout 逐字段相等、`additionalProperties=false`、方法集不相交、body 仅写侧且 65536）、`test_tool_specs_match_toolspec_contract`（`ToolSpec` 契约 + `classify_tool_semantics` 判定） |
| 写未开 `allow_write` 不下发 | `test_tool_visibility_matrix`（12 组配置，含「非布尔真值不算开启」）、`test_allow_write_off_hides_write_tool_but_keeps_read_tool`、`test_allow_write_off_hides_write_tool_from_model`（`/v1/execute` 端到端看模型真实收到的 Schema） |
| 写审批挂起（既有路径） | `test_write_call_suspends_for_approval`（`stop_reason=approval_required`、`pending_tool_calls=[http_request_write]`、`tool_results=[]`） |
| 预算（mode ceiling） | `test_max_requests_per_run_matches_mode_ceiling`、`test_budget_exhausts_per_run_and_reports_error`、`test_budget_is_shared_between_read_and_write_tools`、`test_budget_limit_comes_from_effective_config`、`test_budget_resets_per_tool_set_and_by_explicit_reset`、`test_budget_caps_concurrent_outbound_requests`（4 并发峰值 2） |
| Dry Run 语义 | `test_dry_run_mocks_write_tool_but_really_executes_read_tool`（写 → mock + `side_effects=suppressed`；读 → 真实执行到 guard 并回 `HTTP_BLOCKED_PORT`） |
| 写工具复用 W1-1 guard | `test_write_tool_reuses_ssrf_guard_and_never_connects`（6 个目标，断言 **0 连接**）、`test_write_redirect_cross_origin_strips_credentials_and_rechecks_guard` |
| 写工具真实出网/方法/body | `test_write_tool_actually_sends_post_with_body`、`test_write_tool_defaults_to_post`、`test_write_redirect_preserves_method_and_body_on_307`、`test_write_redirect_downgrades_to_get_on_303` |
| 参数 fail-closed | `test_read_tool_refuses_write_method_and_body`、`test_write_tool_refuses_read_only_method`、`test_write_body_is_validated_before_network` |

## 3. 变异对照说明了什么

- **mut1（风险级）**：把 `http_request_write` 写成 `read_only=True/risk_level=read_only`，`test_tool_specs_match_toolspec_contract`
  与 `test_write_call_suspends_for_approval` 变红 —— 证明「privileged + read_only=False」
  不是装饰，而是「每次调用必须人工批准」的唯一来源（`DryRun` 用例在该变异下会真的出网，
  故用 `-k "not dry_run"` 排除，日志里 `1 deselected` 即此）。
- **mut2（门控）**：`http_write_tool_enabled` 退化成只看 `enabled` → 可见性矩阵 4 组
  与两条「未开不下发」用例变红 —— 证明 `allow_write` 是**独立**开关，不是 `enabled` 的附属。
- **mut3（预算）**：`reserve` 不再判上限 → 4 条预算用例变红 —— 证明上限真的按调用次数生效。
- **mut4（body）**：`content=body_bytes` → `content=None` → POST body / 307 保留 body /
  303 丢 body 三条变红 —— 证明 body 真的进了线协议。
- **mut5（重定向）**：不做 301/302/303 方法降级 → 只有 303 用例变红 —— 证明该语义有测试绑定。

## 4. PG 全量矩阵

**1796 例 / 0 failures / 0 errors / 9 skipped / 951.81s**（`pg_matrix_summary.txt`、
`pg_matrix.log` 完整输出、`postgres_matrix.xml` JUnit）。基线 `main@b1a0828` = 1582 例，
W1-1 = 1757 例，本卡 +39 → 1796 例，**无丢例**；`tests.test_v12_w12_http_write_budget` 39 例
全部在矩阵内且通过（JUnit classname 计数可核）。

跑法：`scripts/test_matrix.sh postgres`（每用例独立 schema，`FA_TEST_PG_URL` 来自
`secret/pg.env`），跑在**独立 worktree**（detach @ `1a7deb2`），解释器用主仓 venv +
`PYTHONPATH` 指向该 worktree。

## 5. 没做什么（边界）

- 未改 `shared/protocols/config_schema.py`（`tools.http_request` 的 Schema/能力门控 = W1-3）；
  服务级用例因此把段直接注入**生效配置**（`effective_config`），不骗过 Schema 校验。
- 未新增 `TOOL_AUDIT` / `record_audit` 调用点（W1-4）。
- 未 push、未改 main、前端零改动。
