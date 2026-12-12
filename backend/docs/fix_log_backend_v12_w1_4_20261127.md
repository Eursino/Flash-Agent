# 工程日志：v1.2 F2 W1-4 —— TOOL_AUDIT 审计落 Console

- 卡片：`t_92a4d069`（[v1.2][W1-4] F2 TOOL_AUDIT 审计落 Console）
- 分支：`v1.2/w1-1-http-tool`（基线 `66b2c3f`，W1-1/2/3 已就位）
- 设计依据：`docs/design/v1.2/02_http_tool.md` §9（审计与可观测）、D6（落点）、D6b（每次调用 1 条）
- 代码/用例提交：`d122e9f`；证据/文档提交见 `docs/evidence/v12_w1_4/`
- 日期：2026-11-27（UTC）

## 1. 范围与结论

| 要求 | 落地 |
|---|---|
| Runtime 每次 `http_request` / `http_request_write` 发审计事件 | `runtime/tool_audit.py::build_event`，由 `runtime/http_tool.py::make_http_handler` 在**每次**调用后调用（成功/失败/guard 拒绝/超预算都记） |
| url 打码、method、status、耗时、truncated、敏感头 `sha256[:16]`、预算计数、SSRF 拦截原因 | §9.1 字段全集，见 `shared/protocols/tool_audit.py::EVENT_FIELDS`；`blocked_reason` 只在 `HTTP_BLOCKED_*` / `HTTP_REDIRECT_BLOCKED` 时写入 |
| Console 落库（复用 `fa_audit_events`） | 新信封 `TOOL_AUDIT`（能力 `tool_audit`）→ `console/services/tool_audit_service.py::ingest_batch`，`action=tool.http_request`、`target_type=tool`、`target_id=<工具名>`、`actor_type=runtime` |
| 查询端点（runtime / 时间 / 工具过滤） | `GET /api/v1/audit-events` 新增 `runtime_id` / `target_type` / `target_id` / `start` / `end` 参数 |
| 敏感信息绝不落明文 | 三层：Runtime 生成时脱敏（URL / 敏感头指纹）→ 共享 `normalize_event` 白名单 → Console 收到非指纹头值时**现场哈希**；事件白名单外的键一律丢弃 |
| 旧 Console 兼容 | Runtime 声明 `tool_audit` 能力；旧 Console NACK `UNSUPPORTED_TYPE` 时 WARN + 停止中心化上报，本地 JSONL 仍留档（§9.2） |
| 断网缓冲 | `<state_dir>/audit/tool_calls-YYYYMMDD.jsonl`，0600、追加、8 MiB 轮转、7 天保留 |

## 2. 变更清单

### Runtime

- `shared/protocols/tool_audit.py`（新）：事件字段白名单、批次上限 32、能力名、
  `normalize_event`（URL 再脱敏、敏感头指纹校验/现场哈希、超长/控制字符收敛）。
- `runtime/tool_audit.py`（新）：`build_event`（§9.1 构造）+ `ToolAuditWriter`
  （本地 JSONL 双写 + 上报队列入队；写盘/入队失败只告警）。
- `runtime/config_store.py`：`tool_audit_buffer`（上限 512）+ `record/peek/ack_tool_audits`，
  语义同遥测 C-03（先 peek 后 ACK，发送失败不出队）。
- `runtime/http_tool.py`：`make_http_handler` 增加 `risk_level` / `audit_sink` /
  `audit_context`，审计在**工具结果构造之前**旁路执行（异常吞掉只 WARN）；
  `build_http_tools` 透传。
- `runtime/control_client.py`：能力清单加 `tool_audit`；新增 `_tool_audit_loop`
  （批次 ≤32、ACK 出队、`UNSUPPORTED_TYPE` 降级停止、其它错误保留重发）；
  配置 `tool_audit_interval_seconds`（默认 5s，`FA_TOOL_AUDIT_INTERVAL_SECONDS`）。
- `runtime/service.py`：`ToolAuditWriter` 按 app 装配；`_local_tools(..., audit_context=)`
  把 `runtime_id/session_key/approval_id` 绑到本次 run 的 HTTP 工具实例；
  `/v1/execute` 与通道 runner 两个调用点都传上下文；`_capabilities()` 显式补 `tool_audit`。

### Console

- `shared/protocols/envelope.py`：新增 `TOOL_AUDIT` 信封类型。
- `console/control/handlers.py`：`_handle_tool_audit`（非 Runtime / 非数组 / 超 32 条 → NACK；
  单条非法跳过并计数，不丢整批）。
- `console/services/tool_audit_service.py`（新）：`ingest_batch`，`request_id=call_id`
  幂等（Runtime ACK 丢失重发不会写第二条），`before=NO_PRIOR_VALUE`、`after=<脱敏快照>`
  （SEC-005 静态门禁要求显式前后态）。
- `console/db/models.py` + `console/migrations/versions/0015_audit_runtime_id.py`：
  `fa_audit_events.runtime_id` 可空列 + `(runtime_id, created_at)` 索引。
- `console/services/audit_service.py`：`record_audit` 增加可选 `runtime_id`。
- `console/api/routes/ops.py` + `console/api/schemas.py`：审计查询过滤参数与
  `AuditEventOut.runtime_id` 回显。
- `docs/contracts/openapi.json`：重导出（109 paths；两副本逐字节一致）。

## 3. 语义与不变量

1. **审计是旁路**：`audit_sink`/`audit_context` 抛错只记 WARNING，`ToolResult` 不变
   （`test_audit_sink_failure_does_not_break_tool_result`）。
2. **每次调用恰好一条**：包括被 SSRF guard 拒绝（不出网）与超预算（不出网）的调用。
3. **URL 口径**：保留 scheme/host/port/path，查询串整体折成 `…`（`redact_url`）；
   `blocked_reason` 再过 `redact_urls`。
4. **敏感头**：只存 `{name: sha256:<16 hex>}`；非敏感头完全不进事件。
5. **归属权威**：`runtime_id` 以连接身份为准（事件自称的 runtime_id 被覆盖）；
   `actor_id` 保留给用户外键（PG 强制），设备审计写 `runtime_id` 列。
6. **幂等**：`(actor_type=runtime, runtime_id, action, target_id, request_id=call_id)` 唯一。
7. **旧端降级**：旧 Console `UNSUPPORTED_TYPE` → Runtime WARN + 出队停止重试；
   本地 JSONL 已是留档载体，不丢审计、不影响工具执行。
8. **表结构**：`fa_audit_events` append-only 触发器仍在；本卡只 INSERT（迁移只加列/索引）。

## 4. 关键取舍

- **为什么新增 `runtime_id` 列**：设计 §9.2 写 `actor_id=runtime_id`，但
  `fa_audit_events.actor_id` 是 `fa_users.id` 外键，PG 实测
  `ForeignKeyViolation`（本卡首轮回归 8 红即此因）。改为可空 `runtime_id` 列，
  既保留「按 runtime 过滤」，又不破坏用户审计外键与 append-only 语义。
- **为什么迁移号 0015**：当前 head 是 `0014_backup_metadata`；v1.2 F1（W2）原计划用
  0015，本卡先行占用后，F1 应接 `0016_*`（已在卡内摘要注明）。
- **为什么时间过滤要补微秒**：`created_at` 是文本列，`'.' (46) < 'Z' (90)`；
  用户给秒级 `...:12Z` 与存储 `...:12.123456Z` 直接比较会错位。实现把 start 归一到
  `.000000Z`、end 归一到 `.999999Z`。
- **为什么 Console 还要哈希明文头**：不信任对端；即使 Runtime 出错把明文放进
  `sensitive_headers`，Console 也只落指纹（`normalize_sensitive_headers`）。

## 5. 测试证据

- 新用例：`tests/test_v12_w14_tool_audit.py`（36 例，覆盖字段齐全 / 脱敏 /
  拦截原因 / 预算 / 本地 JSONL / 上报循环 / Console 落库 / 幂等 / 查询过滤 / 契约形状）。
- 相关回归：W1-1/2/3 三套 HTTP 工具用例 + 控制协议 + 审计导出 + envelope +
  governance + OpenAPI 同步 = 348 passed。
- SEC-005 静态门禁 + before/after 效果级 + 控制面回归 = 33 passed / 1 skipped。
- PG 全量矩阵数字见 `docs/evidence/v12_w1_4/README.md`。

## 6. 复审关注点

1. `_tool_audit_loop` 的 `UNSUPPORTED_TYPE` 分支：出队后 `return`（结束循环），
   是否会在 Console 升级后需要重连才能恢复上报 —— 当前语义是「每次连接重新协商」，
   Runtime 重连即重建循环。
2. 审计查询新增参数改变了 `GET /audit-events` 的 OpenAPI；前端若做严格参数白名单需同步
   （本卡禁触碰前端）。
3. 迁移 0015 与 v1.2 F1 的 0015 号冲突风险：合并时以先在 main 的为准，另一方顺延。
4. `target_id` 过滤是**完全匹配**（工具名），不做前缀模糊，避免把用户审计串进来。
