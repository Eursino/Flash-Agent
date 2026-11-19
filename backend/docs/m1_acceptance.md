# M1 验收对照表（后端）

任务：`t_8a09e544` — FlashAgent 后端 M1（EPIC A + B-01/02 + C-01）
执行时间（UTC）：2026-11-19

| # | 验收项 | 证据 | 结果 |
|---|---|---|---|
| 1 | compat_matrix.md 完成并复制到项目 docs | `docs/compat_matrix.md`（仓库 + 项目根 docs 各一份，19KB，含构造入口/生命周期/Hook/RunSpec/Streaming/Recovery/Session/风险/回归清单） | ✅ |
| 2 | Alembic 0001 建 25 张 fa_ 表，PRAGMA 生效 | `tests/test_db_schema.py`：`test_migration_0001_creates_25_baseline_tables`、`test_pragmas_are_enforced_on_every_connection`、`test_migrated_schema_matches_ddl_baseline`（与 DDL 基线逐句比对） | ✅ |
| 3 | 升级/降级/备份恢复 | `test_downgrade_returns_to_empty_and_upgrade_again`、`tests/test_backup.py::test_backup_restore_roundtrip`（含 WAL 在线库） | ✅ |
| 4 | RBAC 越权（viewer 发布 → 403） | `tests/test_auth_rbac.py::test_viewer_cannot_publish_config` | ✅ |
| 5 | RBAC 资源 scope 双重校验 | `tests/test_console_api.py::test_runtime_scope_isolation`（分组授权只看到授权 Runtime，越界 403） | ✅ |
| 6 | Argon2id / Cookie / CSRF / 限流 | `test_password_hash_is_argon2id`、`test_login_sets_httponly_session_and_readable_csrf_cookie`、`test_csrf_required_for_unsafe_methods`、`test_login_rate_limit_blocks_after_failures` | ✅ |
| 7 | direct = 恰好 1 次模型调用 | `tests/test_runtime_runner.py::test_direct_mode_is_exactly_one_call_without_tools`（断言 `tools is None`、`tool_choice == "none"`、`model_calls == 1`） | ✅ |
| 8 | fast_tool ≤2 次调用 / ≤1 工具批次 / 第二轮禁新工具 | `test_fast_tool_single_batch_and_second_round_forbids_tools`、`test_fast_tool_cannot_exceed_two_calls_even_with_override` | ✅ |
| 9 | 超预算正确终止、不谎报成功 | `test_model_call_budget_exhaustion_returns_incomplete`、`test_tool_round_budget_exhaustion_returns_incomplete`、`tests/test_mocks.py::test_end_to_end_model_budget_exhaustion_over_http`（`state=incomplete`、`stop_reason=budget_exhausted`、`succeeded=False`） | ✅ |
| 10 | 恢复预算独立、Fast 默认 0 | `test_fast_tool_default_recovery_budget_is_zero`、`test_complex_mode_uses_recovery_budget_for_transient_error`、`test_empty_response_uses_recovery_only_when_configured` | ✅ |
| 11 | ToolSelector：未授权工具不进 Schema 且不执行 | `test_tool_selector_excludes_unauthorized_from_schema`、`test_unauthorized_tool_is_not_in_request_and_not_executed`、E2E `test_end_to_end_rogue_tool_request_blocked` | ✅ |
| 12 | Trace：TTFT/TTFV/总耗时/实际计数 | `test_trace_separates_first_token_and_first_visible_token`、`test_trace_counts_match_actual_calls_and_rounds`、E2E 中 `trace.model_calls == 2 / tool_rounds == 1` | ✅ |
| 13 | native 可回退 | `test_factory_falls_back_to_flash_when_native_unavailable`（metadata 记录 `fallback_from=native`）、`test_native_adapter_maps_max_iterations_to_budget_exhausted` | ✅ |
| 14 | Docker 三镜像 + Compose 可启动 Console + Mock LLM | compose v2.40.3 `up -d --build`；容器内冒烟 `scripts/compose_smoke.py` 输出：console `/ready`（WAL、26 表、user_version=2）、login 200、`/me` system_admin、backup 201 succeeded、mock-llm health、非流式回答、流式 8 帧 | ✅ |
| 15 | 非 root / 最小权限 / 持久卷 / 健康检查 / Runtime 不挂 docker.sock | `docker exec flash-agent-console-1 id` → uid=10001(flashagent)；`docker inspect` runtime 仅 `/data`、`/workspace` 两个卷；compose `cap_drop: ALL` + `no-new-privileges`；各服务 HEALTHCHECK 生效（healthy） | ✅ |
| 16 | Mock LLM（响应/工具调用/流式/故障注入） | `tests/test_mocks.py`：text/tool/rogue_tool/empty/error_500/error_429/timeout/malformed 场景 | ✅ |
| 17 | Mock MCP（只读+写工具） | `test_mcp_lists_read_only_and_write_tools`、`test_mcp_write_tool_requires_approval`、`test_mcp_server_side_tool_allowlist` | ✅ |
| 18 | OpenAPI 契约导出 | `/opt/data/projects/flash-agent/docs/contracts/openapi.json`（OpenAPI 3.1.0，26 个 path、55 个 schema） | ✅ |

## 测试与命令

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
.venv/bin/python -m pytest -q          # 全量
.venv/bin/python scripts/export_openapi.py \
    --output ../docs/contracts/openapi.json
```

## 环境说明

- Python 3.13（venv），依赖见 `requirements.txt`。
- 宿主机未安装 `docker compose` 插件，验收使用 compose v2.40.3 独立二进制；
  宿主端口映射到 18000/18090/18091/18080/18092，避免与既有服务冲突。
- 上游 nanobot 未安装在本环境，native 路径通过注入式适配器验证映射契约；
  真实链路测试标记为 `skipif not nanobot_available()`。
