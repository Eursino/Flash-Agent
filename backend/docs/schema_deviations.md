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
    V1 交付窗口内无法同时满足安全（不在控制面拉起任意子进程）与可用性。
  - 影响：UI 新增 MCP 服务时只能选 `http`；服务层 `validate_mcp_settings()` 仍保留
    `command`/`args` 白名单校验，供后续实现 stdio 时复用（历史数据不会被写入非法配置）。
- **MCP `sse` 传输同样在 V1 不交付**（N-02）：`transport="sse"` 在 Schema 层直接 400 拒绝。
  - 理由：Runtime 侧 `runtime/mcp_client.py` 只实现 streamable HTTP（`POST {base_url}/mcp` 的
    JSON-RPC），没有 SSE 事件流客户端；放行 `sse` 会形成与 stdio 同类的「配置存得下、实际用不了」陷阱。
  - 影响：数据库 `ck_fa_mcp_servers_transport` 仍允许历史 `sse` 行（不重建基线表），
    但 API 不再接受新建/更新为 `sse`；`resource_service` 的 `{http, sse}` 分支仅为读取历史行保留。

## 0004_m3_resources（M3，OPS-006 / SEC-005 / §8.4）

- 新增表 `fa_canary_releases`：记录灰度发布批次（版本、目标分组、比例、状态、时间戳），
  支撑 `POST /config-versions/{id}/canary` 的批次追踪与回滚。
- 追加式审计保护：`fa_audit_events` 上的 `TRIGGER fa_audit_events_no_update / no_delete`
  （SEC-005 要求审计链不可篡改；删除/更新直接 `RAISE(ABORT)`）。
- 指标保留索引：`idx_runtime_metrics_bucket(runtime_id, bucket_start)`（§8.4 按分钟聚合 + 保留期清理）。
- 理由：需求要求灰度批次可追踪、审计不可篡改、指标可按时效清理，基线 25 表未建模。

## 0005_artifact_status（M-09 / UI-08）

- `fa_profile_artifacts` 增加列：`status`（`draft|published`）与 `published_at`；
  历史行回填为 `published`（迁移内 `UPDATE ... WHERE published_at IS NULL`）。
- 理由：UI-08「草稿不影响线上」要求 artifact 有独立生效状态；基线表只有版本号，无法表达草稿。
- 影响：新建 artifact 默认 `draft`；只有 `POST /profiles/{id}/artifacts/{aid}:publish` 才置为生效
  （生效版本 = 同 `(profile_id, kind, path)` 下 `published_at` 最新的一条）。

## 未交付列（DTO 层缺口，M-11 遗留）

以下字段需求文档提到但**基线表没有对应列**，本轮不新增列（避免为展示字段重建基线表），
在 `NodeOut` / `RuntimeOut` 中不返回，前端按「缺省不可用」显式降级：

| DTO | 缺失字段 | 说明 |
|---|---|---|
| `NodeOut` | `docker_version` / `containers` / `capacity` | 基线 `fa_nodes` 无对应列；容器明细需实时查询 Docker API，属 Node 侧观测数据，V1 不经 Console 暴露 |
| `RuntimeOut` | `tags` / `components` | 基线 `fa_runtimes` 无 `tags` 列；`components` 是心跳瞬时健康明细（已有 `capabilities` + `in_flight_tasks` 覆盖运维需求） |

已补齐的字段（M-11 主体）：`NodeOut.capabilities/runtime_count/runtime_ids`、
`RuntimeOut.capabilities/group_ids/effective_config_sha256/config_status/in_flight_tasks`、
`AuditEventOut.actor_name/before_sha256/after_sha256/detail`。

## 未改动清单

- 基线 25 张表的列/约束/索引均未修改（`tests/test_db_schema.py` 断言 0001 与基线一致）。
- 未修改 `upstream/nanobot`（审计结论：0 补丁）。
