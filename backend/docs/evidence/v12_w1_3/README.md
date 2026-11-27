# v1.2 W1-3 证据包：F2 配置 Schema + capability 门控 + effective

- 卡片：`t_5d434262`（[v1.2][W1-3] F2 配置Schema+capability门控+effective）
- 分支 / 提交：`v1.2/w1-1-http-tool`，代码+用例 `cf94f2e`（基线 `c14f74d`）
- 设计依据：`docs/design/v1.2/02_http_tool.md` §5.6 / §7 / §12.1（3/4/9）/ §12.2（9）；`00_index.md` D2/D3/D4
- 工程日志：`docs/fix_log_backend_v12_w1_3_20261127.md`
- 复跑入口：`scripts/replay.sh`（`green|baseline|baseline2|mut1..mut5|contract|matrix|leak`）

## 1. 结论

| 门禁 | 结果 | 证据文件 |
|---|---|---|
| 新证伪用例 | **105 passed** | `new_tests_green.log` / `new_tests_green.xml` |
| 基线（`c14f74d` 原样拷入用例） | **1 collection error**（`ImportError: cannot import name 'HTTP_TOOL_CAPABILITY'`） | `baseline_absent.log` |
| 基线 + 仅补符号的垫片（语义全缺） | **94 failed / 11 passed**（11 passed 全是 W1-1/W1-2 既有行为） | `baseline_semantics.log` |
| 变异 1：能力门控不接线 | **3 failed** | `mut1_gating_off.log` |
| 变异 2：`max_response_bytes` 上限放到 10 MiB | **2 failed** | `mut2_resp_max.log` |
| 变异 3：主机名接受裸 `*` / 中缀 `*` | **5 failed** | `mut3_host_wildcard.log` |
| 变异 4：不上报 `http_tool` 能力 | **2 failed** | `mut4_capability.log` |
| 变异 5：主机名语义校验不接线 | **20 failed** | `mut5_semantic_unwired.log` |
| 契约同步 + SEC-005 静态门禁 | **8 passed / 2 skipped**（未改路由 → 项目级副本按既有逻辑 skip；本卡无 `record_audit` 调用点） | `contract_sec005.log` |
| PG 全量矩阵 | **1901 例 / 0 failed / 0 errors / 9 skipped**（976.61s）；W1-2 1796 → 本卡 1901（+105，无丢例） | `pg_matrix.log` / `postgres_matrix.xml` / `pg_matrix_summary.txt` |
| 凭据扫描 | `secret_values=6` / `hits=0` / **verdict=NONE** | `leak_check.log` |

> **项目级契约副本**：`<项目根>/docs/contracts/openapi.json` 已被另一张卡在 09:39 重导出，含
> 本分支还没有的 `DELETE /api/v1/config-versions/{version_id}` operation → 在主仓工作区跑该
> 参数会红；探针在基线 `c14f74d` 上同样 `content_equal=False`（paths 集合相等，差仅该
> operation），**不是本卡引入**。本卡仓库副本仍与 live spec 逐字节一致。详见工程日志 §3.1。

## 2. 用例 ↔ 卡片要求对照（`tests/test_v12_w13_http_config_gate.py`，105 例）

| 卡片要求 | 用例 |
|---|---|
| `ToolsConfig` 增 `http_request{enabled,allow_write,allowed_hosts,denied_hosts,allowed_ports,timeout_seconds,max_response_bytes}`（+设计 §7 的 `max_redirects`/`max_requests_per_run`） | `test_full_valid_section_passes`、`test_section_absent_is_valid_and_means_disabled`、`test_unknown_key_rejected`（`additionalProperties:false`）、`test_section_must_be_object` |
| 默认 `enabled=false` / `allow_write=false` | `test_section_absent_is_valid_and_means_disabled`、`test_policy_defaults_are_fail_closed`、`test_read_gate_requires_strict_true`（`"true"`/`1` 不算开）、`test_allow_write_alone_enables_nothing` |
| `denied_hosts` 永远优先 | `test_allow_and_deny_may_overlap_and_deny_wins`（`evaluate_url` 实测 `HTTP_BLOCKED_HOST`）、`test_allowlist_mode_rejects_unlisted_host` |
| 端口默认 `[80,443]`、其他端口需显式 | `test_policy_defaults_are_fail_closed`（`allowed_ports == (80,443)`）、`test_port_range_rejected`、`test_port_shape_rejected`、`test_port_valid_values_accepted` |
| `timeout` / `max_response_bytes` 有上限（只能收紧） | `test_timeout_bounds`、`test_response_bytes_bounds`、`test_redirect_bounds`、`test_requests_per_run_bounds`、`test_policy_bounds_match_schema_constants`（与 `runtime/http_policy` 逐项对拍） |
| hosts 格式校验（`*.` 前缀通配/IDN/长度/条数） | `test_host_format_rejected`（18 形态）、`test_host_format_accepted`（9 形态）、`test_hosts_count_limit`、`test_host_too_long_rejected`、`test_host_normalized_duplicate_rejected` |
| 校验错误码清晰 | `test_semantic_errors_do_not_duplicate_schema_errors`、错误文本带字段路径 + `HTTP_HOST_FORMAT_INVALID`/`HTTP_HOST_DUPLICATE`；`test_partial_template_validation_also_rejects_bad_host`（发布前拦截） |
| `config_service` effective + capability 门控（enabled 严格 True 才下发读工具；写另需 `allow_write`） | `test_write_gate_requires_enabled_and_allow_write`、`test_enabled_offers_read_only_tool`、`test_allow_write_offers_write_tool`、`test_default_off_hides_both_tools` |
| 旧 Runtime 零破坏（生效配置剔除该段，其余 tools 原样） | `test_effective_config_strips_section_for_runtime_without_capability`、`test_effective_config_keeps_section_for_capable_runtime`、`test_gating_removes_empty_tools_key`、`test_old_runtime_effective_config_applies_cleanly`（完整 Schema 校验通过）、`test_gating_does_not_mutate_input_body`、`test_gating_is_fail_closed_on_unparsable_capabilities`、`test_gating_handles_non_list_capabilities` |
| effective 自洽（sha 在门控之后） | `test_effective_sha_is_computed_after_gating`（同配置 + 两台能力不同的机器 → sha 不同）、`test_effective_config_of_unknown_runtime_does_not_crash` |
| Runtime 能力上报 | `test_runtime_client_declares_capability_by_default`、`test_runtime_ready_reports_capability`（`/ready` 实际响应）、`test_runtime_appends_capability_even_if_config_list_trimmed`（整体替换能力清单也补齐） |

## 3. 变异对照说明了什么

- **mut1（门控）**：`apply_runtime_sections` 不再调用 `apply_capability_gating` → 3 条 effective
  用例变红 —— 证明「旧 Runtime 拿不到该段」不是 Schema 的副作用，而是拼装点里的显式剔除。
- **mut2（上限）**：`HTTP_REQUEST_RESPONSE_BYTES_MAX` 从 262144 改成 10485760 → 值域用例与
  两侧对拍用例变红 —— 证明「响应体硬上限不可配置超过 256 KiB」有测试绑定。
- **mut3（主机名）**：接受裸 `*` 与中缀 `*` → 5 例变红（含单层模板校验）—— 证明 §5.6 的
  「只允许 `*.` 前缀通配」不是文档口头约定。
- **mut4（能力上报）**：默认清单与 `_capabilities()` 的显式补齐都去掉 → 2 例变红 ——
  证明能力名必须由 Runtime 主动声明，Console 门控不会猜。
- **mut5（语义接线）**：`config_errors` 不再合并 `http_request_config_errors` → 20 例变红 ——
  证明非法主机名会被**发布前**的单一判定入口挡住（而不是运行期才失败）。

## 4. PG 全量矩阵

```
tests=1901  failures=0  errors=0  skipped=9  duration=976.61s
```

- 口径：`FA_TEST_DB_DIALECT=postgres`，每用例独立 schema（`t_<hex>`，结束 `DROP SCHEMA CASCADE`）；
- 无丢例：W1-2 的 1796 例全在，本卡新增 105 例全在（`tests/test_v12_w13_http_config_gate.py`）；
- W1-1（118 + 57 例）与 W1-2（39 例）复跑全绿 —— 本卡没有改 guard/工具/预算代码。

## 5. 复跑

```bash
# 新用例（需 FA_TEST_PG_URL 或 secret/pg.env）
bash docs/evidence/v12_w1_3/scripts/replay.sh green

# 基线与变异（脚本自建独立 worktree，跑完回滚）
bash docs/evidence/v12_w1_3/scripts/replay.sh baseline
bash docs/evidence/v12_w1_3/scripts/replay.sh baseline2
bash docs/evidence/v12_w1_3/scripts/replay.sh mut1   # … mut2 mut3 mut4 mut5

# 契约 + SEC-005 门禁 / PG 全量 / 凭据扫描
bash docs/evidence/v12_w1_3/scripts/replay.sh contract
bash docs/evidence/v12_w1_3/scripts/replay.sh matrix
bash docs/evidence/v12_w1_3/scripts/replay.sh leak
```

> `baseline2` 的垫片只存在于临时 worktree（补 4 个符号使用例可 collect，语义全缺），
> 目的是让基线失败来自**行为**而不是导入错误；垫片不进入任何提交。
