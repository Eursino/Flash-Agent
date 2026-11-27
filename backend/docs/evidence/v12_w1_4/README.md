# v1.2 W1-4 证据包：F2 TOOL_AUDIT 审计事件 + Console 落库/查询

- 卡片：`t_92a4d069`（[v1.2][W1-4] F2 TOOL_AUDIT 审计落 Console）
- 分支 / 提交：`v1.2/w1-1-http-tool`
  - `d122e9f` 代码 + 用例 + 契约（基线 `66b2c3f`）
  - `b17c3f4` 迁移 0015 的冻结 SQLite 链 + head 断言跟随（本卡引入 0015 后必须有）
- 设计依据：`docs/design/v1.2/02_http_tool.md` §9（审计与可观测）/ D6（落点）/ D6b（每次调用 1 条）
- 工程日志：`docs/fix_log_backend_v12_w1_4_20261127.md`
- 复跑入口：`scripts/replay.sh`（`green|baseline|mut1..mut5|contract|matrix|leak`）

## 1. 结论

| 门禁 | 结果 | 证据文件 |
|---|---|---|
| 新证伪用例 | **36 passed** | `new_tests_green.log` / `new_tests_green.xml` |
| 基线（`66b2c3f` 原样拷入用例） | **1 collection error**（`ImportError: MAX_TOOL_AUDIT_BUFFER / shared.protocols.tool_audit` 不存在） | `baseline.log` |
| 变异 1：handler 不发审计事件 | **8 failed** | `mut1.log` |
| 变异 2：Console 不做 call_id 幂等去重 | **1 failed** | `mut2.log` |
| 变异 3：共享层 URL 不脱敏 | **4 failed** | `mut3.log` |
| 变异 4：不注册 `TOOL_AUDIT` handler | **10 failed** | `mut4.log` |
| 变异 5：Runtime 不上报 `tool_audit` 能力 | **4 failed** | `mut5.log` |
| 契约同步 + SEC-005 静态/效果级门禁 | **9 passed / 1 skipped**（skip = 本机无 `pg_dump` 的升级链路用例） | `contract_sec005.log` |
| PG 全量矩阵 | **1929 passed / 0 failed / 0 errors / 8 skipped**（1937 例，972.89s） | `pg_matrix.log` / `postgres_matrix.xml` |
| 与 W1-3 对账 | baseline 1901 → new 1937（**+36**，`baseline_minus_new=0`） | `matrix_reconcile.txt` |
| 凭据扫描 | `secret_values=6` / `hits=0` / **verdict=NONE** | `leak_check.log` |

> **首轮全量矩阵 10 红（已修，留档）**：`pg_matrix_round1_head_mismatch.log`。
> 根因不是本卡功能：新增迁移 0015 后 5 处用例硬编码 head=`0014_backup_metadata`，
> 且 `scripts/sqlite_upgrade/` 冻结链 head 仍是 0014（`--upgrade-source` fail-closed）。
> 修法：`b17c3f4` 追加 `ddl/0015_audit_runtime_id.sql`（3 条方言无关语句）+ manifest
> 更新 sha256；用例断言改为跟随 `TOOL.code_alembic_head()`（不再写死版本号）。

## 2. 用例 ↔ 卡片要求对照（`tests/test_v12_w14_tool_audit.py`，36 例）

| 卡片要求 | 用例 |
|---|---|
| 每次调用发审计事件（读 + 写） | `test_success_event_has_all_fields`、`test_write_tool_event_is_privileged_and_has_no_body`、`test_handler_without_sink_does_not_emit` |
| url 打码 / method / status / 耗时 / truncated / 敏感头 sha256[:16] / 预算计数 | `test_success_event_has_all_fields`（逐字段断言）、`test_truncated_and_duration_recorded`、`test_budget_exceeded_is_audited` |
| SSRF 拦截原因（guard 拒绝也留痕） | `test_ssrf_private_target_is_audited_as_blocked`（0 出网 + `blocked_reason`）、`test_ssrf_metadata_target_is_audited`、`test_redirect_blocked_is_audited_with_reason` |
| 敏感信息绝不落明文 | `test_url_query_redacted`（并入字段用例）、`test_normalize_event_drops_unknown_fields_and_hashes_plaintext_header`、`test_console_hashes_plaintext_header_and_never_stores_it`、`test_console_ingest_writes_redacted_audit_rows` |
| 审计是旁路（不影响工具结果） | `test_audit_sink_failure_does_not_break_tool_result`、`test_audit_context_failure_does_not_break_tool_result` |
| 断网缓冲（本地 JSONL 0600 / 轮转） | `test_local_jsonl_written_with_0600`、`test_local_jsonl_rotates_at_size_limit`、`test_writer_rejects_unknown_tool` |
| 上报队列（peek→ACK 才出队、上限） | `test_store_buffer_peek_ack_and_bounded`、`test_store_buffer_is_bounded`、`test_tool_audit_loop_batches_by_32_and_acks`、`test_tool_audit_loop_keeps_events_on_transient_failure` |
| 旧 Console 降级（`UNSUPPORTED_TYPE`） | `test_tool_audit_loop_stops_on_unsupported_type`、`test_tool_audit_loop_skipped_without_capability`、`test_runtime_declares_tool_audit_capability` |
| Console 落库（复用 `fa_audit_events`，SEC-005 前后态） | `test_console_ingest_writes_redacted_audit_rows`、`test_console_records_failure_outcome`、`test_console_rows_satisfy_before_after_invariant` |
| 整批结构校验 / 单条脏数据只跳过 | `test_console_rejects_non_runtime_sender`、`test_console_rejects_oversized_batch`、`test_console_rejects_non_list_events`、`test_console_skips_invalid_events_but_keeps_valid` |
| 幂等（ACK 丢失重发不重复落库） | `test_console_dedupes_runtime_retry_by_call_id` |
| 查询过滤（runtime / 时间 / 工具）+ 参数契约 | `test_query_filter_by_runtime_and_tool`、`test_query_filter_by_time_window`、`test_query_rejects_bad_time`、`test_query_params_documented_in_openapi` |
| 两侧契约同源（Runtime 事件原样过 Console 白名单） | `test_runtime_event_passes_console_normalization` |

## 3. 变异对照说明了什么

- **mut1（不发事件）**：`make_http_handler` 的审计分支改成 `if False` → 8 例红
  （字段/拦截/预算/写工具/JSONL 上报链）。证明「每次调用一条」真的由 handler 触发。
- **mut2（不去重）**：删除 `_already_recorded` 判定 → 1 例红（重发写第二条审计行）。
  证明幂等不是靠 Runtime 单方保证。
- **mut3（不脱敏）**：共享层不再 `redact_url` → 4 例红（Runtime 事件、Console 落库、
  JSONL 文本）。证明 URL 打码在**共享白名单层**，不依赖调用方自觉。
- **mut4（不注册 handler）**：`_HANDLERS` 去掉 `TOOL_AUDIT` → 10 例红（全部落库/查询用例）。
  证明 Console 端到端路径真实经过控制面信封，而不是测试直接调 service。
- **mut5（不上报能力）**：能力清单与 `_capabilities()` 都不补 `tool_audit` → 4 例红
  （循环直接退出、批次不上报）。证明「能力协商 → 上报循环」是硬门控。

## 4. PG 全量矩阵

```
tests=1937  failures=0  errors=0  skipped=8  duration=972.89s
```

- 口径：`FA_TEST_DB_DIALECT=postgres`，每用例独立 schema（`t_<hex>`），结束 `DROP SCHEMA CASCADE`；
- 无丢例：与 W1-3 的 `postgres_matrix.xml` 按 `classname::name` 对账，
  `baseline_minus_new=0`、`new_minus_baseline=36`（全部为本卡新用例）；
- 迁移 0015 在 PG 上跑通：`test_migration_dialects`（单 head / fresh install 往返）、
  `test_pg_matrix`（head + 往返）、`test_pg_backup`（备份恢复 head）全绿；
- 本卡新增 36 例覆盖 `TOOL_AUDIT`；W1-1/2/3 的 HTTP 工具用例复跑全绿。

## 5. 复跑

```bash
# 新用例（需 FA_TEST_PG_URL 或 secret/pg.env）
bash docs/evidence/v12_w1_4/scripts/replay.sh green

# 基线与变异（脚本自建独立 worktree，跑完丢弃）
bash docs/evidence/v12_w1_4/scripts/replay.sh baseline
bash docs/evidence/v12_w1_4/scripts/replay.sh mut1   # … mut2 mut3 mut4 mut5

# 契约 + SEC-005 门禁 / PG 全量 / 凭据扫描
bash docs/evidence/v12_w1_4/scripts/replay.sh contract
bash docs/evidence/v12_w1_4/scripts/replay.sh matrix
bash docs/evidence/v12_w1_4/scripts/replay.sh leak
```

## 6. 边界声明

- 未 push、未改 `main`（`main@b1a0828` 未动）；未触碰前端。
- 项目级契约副本 `<项目根>/docs/contracts/openapi.json` 已随本卡重导出，与仓库副本
  `cmp` 逐字节一致；该文件是并行卡的竞争文件，合并进 main 后应再导出一次。
- 迁移号 0015 已被本卡占用：v1.2 F1（W2）若原计划 0015，应顺延为 0016。
