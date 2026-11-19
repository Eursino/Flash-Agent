# Schema 偏离说明（相对 FA-PRD-SRS-001 DDL 基线）

基线文件：`docs/schema_baseline_v1.sql`（项目根 `docs/FlashAgent_Console_SQLite_schema_v1.sql`），25 张 `fa_` 表。
`migration 0001_initial` 与之逐句一致；以下增量迁移**不修改基线表定义**，只补充需求要求但基线未建模的状态，
供审查核对。

## 0002_user_sessions（M1，SEC-001）

- 新增表 `fa_user_sessions`：`id / user_id / token_hash / csrf_hash / user_agent / ip_address / created_at / expires_at / revoked_at / last_seen_at`，索引 `idx_user_sessions_user(user_id, expires_at)`。
- 理由：SEC-001 要求「会话过期 / 强制退出」。基线 25 表中没有服务端会话表，若只依赖签名 Cookie，
  无法在服务端撤销单个会话，也无法实现管理员强制下线（M1 已实现 `PATCH /users/{id}` 触发撤销）。
- 影响：无基线表变更；外键指向 `fa_users(id)`，级联策略与其他表一致。

## 0003_control_plane（M2，§7.5 / CFG-001~007）

1. `fa_config_versions` 增加列：`apply_status`（`''|applying|applied|failed|rolled_back`）、`applied_at`、
   `rolled_back_at`、`applied_config_json`；`fa_runtimes` 增加 `applied_config_json`。
   - 理由：基线 `fa_config_versions.status` 的 CHECK 仅允许 `draft/validated/published/retired`，
     而 CFG-001 要求发布后进入 `applying → applied/failed → rolled_back`。直接扩展基线 CHECK 需要重建表，
     且该表被 `fa_runtime_config_bindings` 等表外键引用；因此把发布后生命周期记录在 `apply_status`，
     由 `config_service` 统一暴露为 `lifecycle_status`（API 契约不暴露两个字段的歧义）。
   - `applied_config_json`：保存 Runtime 实际应用后的有效配置快照，用于 desired/applied/last_good 三方对账
     与回滚依据（CFG-005 / CFG-007）；不保存任何密钥明文。
2. 新增表 `fa_control_messages`：`(device_type, device_id, direction, message_id)` 唯一，带 `response_json`。
   - 理由：§7.5 要求「重复命令返回既有结果」。内存去重在 Console 重启后失效，故持久化入站消息与响应，
     使幂等语义跨进程重启成立（E2E 未直接重启 Console，但 `tests/test_control_protocol.py` 覆盖同进程重放，
     持久化保证重启后仍可判定）。
3. 索引：`idx_config_apply_status`、`idx_control_messages_time`，用于对账查询与按保留期清理
   （`control_message_retention_seconds`，默认 3600s）。

## 未交付能力（显式登记）

- **MCP `stdio` 传输在 V1 不交付**（M-03）：`McpServerCreate` / `McpServerPatch` 的 `transport="stdio"`
  在 Schema 层直接拒绝（400 `VALIDATION_ERROR`），不再出现「配置存得下但永远无法发现/调用」的假实现。
  - 理由：stdio 需要进程托管、生命周期与凭证隔离，以及与 `nanobot` 上游 MCP 客户端的传输适配，
    V1 交付窗口内无法同时满足安全（不在控制面拉起任意子进程）与可用性；HTTP/SSE 传输已完整可用。
  - 影响：UI 新增 MCP 服务时只能选 `http` / `sse`；服务层 `validate_mcp_settings()` 仍保留
    `command`/`args` 白名单校验，供后续实现 stdio 时复用（历史数据不会被写入非法配置）。

## 未改动清单

- 基线 25 张表的列/约束/索引均未修改（`tests/test_db_schema.py` 断言 0001 与基线一致）。
- 未修改 `upstream/nanobot`（审计结论：0 补丁）。
