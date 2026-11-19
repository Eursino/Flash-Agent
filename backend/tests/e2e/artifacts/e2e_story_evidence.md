# FlashAgent M2 第一条端到端故事 · 运行证据

- 开始：2026-11-19T14:10:51Z
- 结束：2026-11-19T14:11:01Z
- 结论：PASS

## 步骤

| 步骤 | 状态 | 时间 |
|---|---|---|
| Console 启动（SQLite 迁移 + 管理面 + Mock LLM/MCP） | ok | 2026-11-19T14:10:52Z |
| 创建并发布公司默认配置（三级继承第 1 层） | ok | 2026-11-19T14:10:53Z |
| Console 创建一次性注册 Token（Node + Runtime） | ok | 2026-11-19T14:10:53Z |
| 启动 Node Supervisor 与 Runtime 容器 | ok | 2026-11-19T14:10:53Z |
| 创建 partial 层模板（继承验证） | ok | 2026-11-19T14:10:58Z |
| 修改 max_model_calls 并发布新版本 | ok | 2026-11-19T14:10:58Z |
| Runtime 本地执行并写入 Session（断连可用性预演） | ok | 2026-11-19T14:10:59Z |
| E2E 故事完成 | ok | 2026-11-19T14:11:01Z |

## 断言

| 断言 | 结果 | 详情 |
|---|---|---|
| AT-001 Runtime 自动注册并 Online | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:10:53.192075Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| AT-001 Node Online | PASS | `[{"id": "a1b4065e-07e8-4c58-b675-d9069d344e92", "name": "node-e2e-1", "host_label": "", "status": "online", "version": "0.1.0", "protocol_version": "1.0", "last_seen_at": "2026-11-19T14:10:58.342298Z", "created_at": "2026-11-19T14:10:53.056…` |
| AT-001 初始配置 applied_version 上报 | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:10:53.192075Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| AT-007 Runtime 上报 CONFIG_APPLIED 且版本一致 | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:10:58.643794Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| AT-007 本地有效配置 max_model_calls=3 | PASS | `{"applied_version_id": "932cc872-1806-40f7-9fd9-aa6493973d53", "applied_version_no": 1, "applied_sha256": "760b0a01ab0367fdd52ec9bd072bb606777a7cc16af695b2008d9d7d35478eee", "applied_at": "2026-11-19T14:10:58.579846Z", "change_class": "hot_…` |
| AT-007 desired/applied 对账 in_sync | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "desired_version_id": "932cc872-1806-40f7-9fd9-aa6493973d53", "applied_version_id": "932cc872-1806-40f7-9fd9-aa6493973d53", "last_good_version_id": "932cc872-1806-40f7-9fd9-aa6493973d53…` |
| AT-007 last_good 缓存已更新 | PASS | `"932cc872-1806-40f7-9fd9-aa6493973d53"` |
| AT-008 非法 Schema 校验不通过（不应用） | PASS | `"{\"data\":{\"valid\":false,\"errors\":[\"runner/max_model_calls: 0 is less than the minimum of 1\"]},\"request_id\":\"c4fbf09789d14ed48db90569b87cd502\"}"` |
| AT-008 未通过校验的版本拒绝发布 | PASS | `{"status": 409, "body": "{\"error\":{\"code\":\"VERSION_NOT_VALIDATED\",\"message\":\"只有已验证版本可以发布\",\"details\":{}},\"request_id\":\"0c3e579bcb3442978c70350f350a37a6\"}"}` |
| AT-008 Runtime 保持 last_good 版本继续服务 | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:10:58.643794Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| AT-004 Agent 测试通过 | PASS | `{"id": "75dd6e2e-e5e6-43ce-b152-aa13678e9439", "runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "level": "agent_e2e", "level_label": "L4 Agent 端到端", "mode": "fast_tool", "status": "succeeded", "metrics": {"stage": "running", "model_cal…` |
| AT-004 真实 model_calls == 2 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 3, "ttfv_ms": 3, "total_ms": 41, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:904e3853-efee-44ee-8ac4-0…` |
| AT-004 真实 tool_rounds == 1 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 3, "ttfv_ms": 3, "total_ms": 41, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:904e3853-efee-44ee-8ac4-0…` |
| 观测：TTFT/TTFV 已采集 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 3, "ttfv_ms": 3, "total_ms": 41, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:904e3853-efee-44ee-8ac4-0…` |
| Mock LLM 实际调用 2 次 | PASS | `{"calls": 2}` |
| Mock MCP 实际调用 1 次 | PASS | `{"calls": 1}` |
| 测试会话与生产 Session 隔离 | PASS | `"test:904e3853-efee-44ee-8ac4-0eaa365630bf:75dd6e2e-e5e6-43ce-b152-aa13678e9439"` |
| AT-003 Direct 单次 LLM 且无工具调用 | PASS | `{"trace": {"ttft_ms": 17, "ttfv_ms": 17, "first_visible_answer_ms": 17, "total_ms": 23, "model_calls": 1, "tool_rounds": 0, "tool_exec_ms": 0, "prompt_tokens": 2, "completion_tokens": 6, "usage_estimated": false, "recovery_calls": 0, "strea…` |
| AT-005 工具风暴遵守预算（严格上限内停止，无越界） | PASS | `{"state": "completed", "stop_reason": "completed", "trace": {"ttft_ms": 3, "ttfv_ms": 3, "first_visible_answer_ms": 18, "total_ms": 19, "model_calls": 2, "tool_rounds": 1, "tool_exec_ms": 0, "prompt_tokens": 20, "completion_tokens": 18, "us…` |
| AT-006 空响应不无限重试（model_calls<=1 且未完成） | PASS | `{"state": "incomplete", "trace": {"ttft_ms": null, "ttfv_ms": null, "first_visible_answer_ms": null, "total_ms": 25, "model_calls": 1, "tool_rounds": 0, "tool_exec_ms": 0, "prompt_tokens": 0, "completion_tokens": 0, "usage_estimated": false…` |
| AT-006 格式错误受恢复预算控制（无隐式重试） | PASS | `{"state": "failed", "stop_reason": "provider_error", "trace": {"ttft_ms": null, "ttfv_ms": null, "first_visible_answer_ms": null, "total_ms": 12, "model_calls": 1, "tool_rounds": 0, "tool_exec_ms": 0, "prompt_tokens": 0, "completion_tokens"…` |
| Supervisor 重启成功 | PASS | `{"id": "e544a67c-0745-4cba-ad02-bcf79825b775", "runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "node_id": "a1b4065e-07e8-4c58-b675-d9069d344e92", "operation_type": "restart", "status": "succeeded", "phase": "online", "requested_by": "…` |
| 阶段上报 draining | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 stopping | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 starting | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 health_checking | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 online | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 容器确实被停止并启动 | PASS | `{"stop": 1, "start": 2}` |
| 重启后重新 Online | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:10:59.436882Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 重启后 applied_version 保留 | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:10:59.436882Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 重启后配置保留（max_model_calls=3） | PASS | `{"applied_version_id": "932cc872-1806-40f7-9fd9-aa6493973d53", "applied_version_no": 1, "applied_sha256": "760b0a01ab0367fdd52ec9bd072bb606777a7cc16af695b2008d9d7d35478eee", "applied_at": "2026-11-19T14:10:58.579846Z", "change_class": "hot_…` |
| 重启后 Session 保留 | PASS | `{"messages": [{"content": "记住：合同编号 TEST-001", "role": "user"}, {"content": "这是 Mock LLM 的回答：已收到你的请求。", "role": "assistant"}], "session_key": "session-e2e-1", "updated_at": "2026-11-19T14:10:59.191627Z"}` |
| AT-009 同一 Idempotency-Key 返回既有 Operation | PASS | `{"status": 200, "body": "{\"data\":{\"id\":\"e544a67c-0745-4cba-ad02-bcf79825b775\",\"runtime_id\":\"904e3853-efee-44ee-8ac4-0eaa365630bf\",\"node_id\":\"a1b4065e-07e8-4c58-b675-d9069d344e92\",\"operation_type\":\"restart\",\"status\":\"suc…` |
| AT-009 未重复执行重启 | PASS | `{"stop_count": 1, "before": 1}` |
| AT-002 一次性 Token 重放被拒绝 | PASS | `{"status": 409, "body": "{\"error\":{\"code\":\"ENROLLMENT_CONSUMED\",\"message\":\"注册令牌已被使用\",\"details\":{}},\"request_id\":\"8f9493d1b16e4114afdc3b67cdcacaad\"}"}` |
| AT-011 Console 断连期间 Runtime 继续服务 | PASS | `{"succeeded": true, "model_calls": 1}` |
| AT-011 断连期间使用 last_good 配置 | PASS | `{"applied_version_id": "932cc872-1806-40f7-9fd9-aa6493973d53", "applied_version_no": 1, "applied_sha256": "760b0a01ab0367fdd52ec9bd072bb606777a7cc16af695b2008d9d7d35478eee", "applied_at": "2026-11-19T14:10:58.579846Z", "change_class": "hot_…` |
| AT-011 Console 恢复后 Runtime 自动重连 | PASS | `{"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:11:00.552807Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| AT-012 权限不足的 viewer 发布配置被 403 拒绝 | PASS | `{"status": 403, "body": "{\"error\":{\"code\":\"FORBIDDEN\",\"message\":\"缺少权限: configs:publish\",\"details\":{}},\"request_id\":\"90367f7112ab4603ad5095ba3e16d16c\"}"}` |
| AT-012 越权尝试已写审计（outcome=denied） | PASS | `[{"id": "ea1a4c67-4bc3-4e72-a9c6-40b404c94ace", "actor_id": "at-012-viewer", "actor_type": "user", "action": "authorization.denied", "target_type": "http_request", "target_id": "POST /api/v1/config-versions/932cc872-1806-40f7-9fd9-aa6493973…` |
| AT-013 business_write 未审批被拒绝，且无业务写入 | PASS | `{"is_error": true, "structured": {"error_code": "WRITE_APPROVAL_REQUIRED"}, "tickets": []}` |
| Runtime 掉线后控制面标记 offline | PASS | `{"id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "node_id": "a1b4065e-07e8-4c58-b675-d9069d344e92", "name": "合同助手01", "status": "offline", "runtime_version": "0.1.0", "protocol_version": "1.0", "desired_version_id": "932cc872-1806-40f7-9fd9-a…` |
| AT-010 Runtime 崩溃后由 Node 远程恢复并健康检查通过 | PASS | `{"operation": "succeeded", "runtime": {"runtime_id": "904e3853-efee-44ee-8ac4-0eaa365630bf", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T14:11:01.137675Z", "runtime_version": "0.1.0", "capabilities": ["flash",…` |

## P0 验收矩阵（AT-001～AT-013）

| 用例 | 断言数 | 失败 | 结论 |
|---|---|---|---|
| AT-001 | 3 | 0 | PASS |
| AT-002 | 1 | 0 | PASS |
| AT-003 | 1 | 0 | PASS |
| AT-004 | 3 | 0 | PASS |
| AT-005 | 1 | 0 | PASS |
| AT-006 | 2 | 0 | PASS |
| AT-007 | 4 | 0 | PASS |
| AT-008 | 3 | 0 | PASS |
| AT-009 | 2 | 0 | PASS |
| AT-010 | 1 | 0 | PASS |
| AT-011 | 3 | 0 | PASS |
| AT-012 | 2 | 0 | PASS |
| AT-013 | 1 | 0 | PASS |
