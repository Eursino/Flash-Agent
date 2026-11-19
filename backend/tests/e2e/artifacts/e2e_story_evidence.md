# FlashAgent M2 第一条端到端故事 · 运行证据

- 开始：2026-11-19T11:41:50Z
- 结束：2026-11-19T11:41:54Z
- 结论：PASS

## 步骤

| 步骤 | 状态 | 时间 |
|---|---|---|
| Console 启动（SQLite 迁移 + 管理面 + Mock LLM/MCP） | ok | 2026-11-19T11:41:51Z |
| 创建并发布公司默认配置（三级继承第 1 层） | ok | 2026-11-19T11:41:52Z |
| Console 创建一次性注册 Token（Node + Runtime） | ok | 2026-11-19T11:41:52Z |
| 启动 Node Supervisor 与 Runtime 容器 | ok | 2026-11-19T11:41:52Z |
| 创建 partial 层模板（继承验证） | ok | 2026-11-19T11:41:52Z |
| 修改 max_model_calls 并发布新版本 | ok | 2026-11-19T11:41:52Z |
| Runtime 本地执行并写入 Session（断连可用性预演） | ok | 2026-11-19T11:41:52Z |
| E2E 故事完成 | ok | 2026-11-19T11:41:54Z |

## 断言

| 断言 | 结果 | 详情 |
|---|---|---|
| Runtime 自动注册并 Online | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:41:52.169418Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Node Online | PASS | `[{"id": "15860c56-b6de-4876-ab87-124c855b4410", "name": "node-e2e-1", "host_label": "", "status": "online", "version": "0.1.0", "protocol_version": "1.0", "last_seen_at": "2026-11-19T11:41:52.261502Z", "created_at": "2026-11-19T11:41:52.018…` |
| 初始配置 applied_version 上报 | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:41:52.169418Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Runtime 上报 CONFIG_APPLIED 且版本一致 | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:41:52.484452Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 本地有效配置 max_model_calls=3 | PASS | `{"applied_version_id": "82b9be46-27db-4a84-8ed6-018ec5031cab", "applied_version_no": 1, "applied_sha256": "412cbde73a4795d7e930dd84b1843dfff42e8907c22c343ba7d80954c3841fe0", "applied_at": "2026-11-19T11:41:52.471404Z", "change_class": "hot_…` |
| desired/applied 对账 in_sync | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "desired_version_id": "82b9be46-27db-4a84-8ed6-018ec5031cab", "applied_version_id": "82b9be46-27db-4a84-8ed6-018ec5031cab", "last_good_version_id": "82b9be46-27db-4a84-8ed6-018ec5031cab…` |
| last_good 缓存已更新 | PASS | `"82b9be46-27db-4a84-8ed6-018ec5031cab"` |
| Agent 测试通过 | PASS | `{"id": "11e3bbd4-d7dd-466d-819d-ae8fb01cd39f", "runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "level": "agent_e2e", "level_label": "L4 Agent 端到端", "mode": "fast_tool", "status": "succeeded", "metrics": {"stage": "running", "model_cal…` |
| 真实 model_calls == 2 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 9, "ttfv_ms": 9, "total_ms": 62, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:2e0285cc-5546-4d3c-9392-6…` |
| 真实 tool_rounds == 1 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 9, "ttfv_ms": 9, "total_ms": 62, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:2e0285cc-5546-4d3c-9392-6…` |
| TTFT/TTFV 已采集 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 9, "ttfv_ms": 9, "total_ms": 62, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:2e0285cc-5546-4d3c-9392-6…` |
| Mock LLM 实际调用 2 次 | PASS | `{"calls": 2}` |
| Mock MCP 实际调用 1 次 | PASS | `{"calls": 1}` |
| 测试会话与生产 Session 隔离 | PASS | `"test:2e0285cc-5546-4d3c-9392-6bc8694f9afc:11e3bbd4-d7dd-466d-819d-ae8fb01cd39f"` |
| Supervisor 重启成功 | PASS | `{"id": "acd6ab75-7991-40f0-b80a-6f7837de374f", "runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "node_id": "15860c56-b6de-4876-ab87-124c855b4410", "operation_type": "restart", "status": "succeeded", "phase": "online", "requested_by": "…` |
| 阶段上报 draining | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 stopping | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 starting | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 health_checking | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 online | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 容器确实被停止并启动 | PASS | `{"stop": 1, "start": 2}` |
| 重启后重新 Online | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:41:53.384903Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 重启后 applied_version 保留 | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:41:53.384903Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 重启后配置保留（max_model_calls=3） | PASS | `{"applied_version_id": "82b9be46-27db-4a84-8ed6-018ec5031cab", "applied_version_no": 1, "applied_sha256": "412cbde73a4795d7e930dd84b1843dfff42e8907c22c343ba7d80954c3841fe0", "applied_at": "2026-11-19T11:41:52.471404Z", "change_class": "hot_…` |
| 重启后 Session 保留 | PASS | `{"messages": [{"content": "记住：合同编号 TEST-001", "role": "user"}, {"content": "这是 Mock LLM 的回答：已收到你的请求。", "role": "assistant"}], "session_key": "session-e2e-1", "updated_at": "2026-11-19T11:41:52.945771Z"}` |
| AT-009 同一 Idempotency-Key 返回既有 Operation | PASS | `{"status": 200, "body": "{\"data\":{\"id\":\"acd6ab75-7991-40f0-b80a-6f7837de374f\",\"runtime_id\":\"2e0285cc-5546-4d3c-9392-6bc8694f9afc\",\"node_id\":\"15860c56-b6de-4876-ab87-124c855b4410\",\"operation_type\":\"restart\",\"status\":\"suc…` |
| AT-009 未重复执行重启 | PASS | `{"stop_count": 1, "before": 1}` |
| AT-002 一次性 Token 重放被拒绝 | PASS | `{"status": 409, "body": "{\"error\":{\"code\":\"ENROLLMENT_CONSUMED\",\"message\":\"注册令牌已被使用\",\"details\":{}},\"request_id\":\"64e576ed9a304a8e8a04646f21226184\"}"}` |
| AT-011 Console 断连期间 Runtime 继续服务 | PASS | `{"succeeded": true, "model_calls": 1}` |
| AT-011 断连期间使用 last_good 配置 | PASS | `{"applied_version_id": "82b9be46-27db-4a84-8ed6-018ec5031cab", "applied_version_no": 1, "applied_sha256": "412cbde73a4795d7e930dd84b1843dfff42e8907c22c343ba7d80954c3841fe0", "applied_at": "2026-11-19T11:41:52.471404Z", "change_class": "hot_…` |
| AT-011 Console 恢复后 Runtime 自动重连 | PASS | `{"runtime_id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:41:54.609863Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Runtime 掉线后控制面标记 offline | PASS | `{"id": "2e0285cc-5546-4d3c-9392-6bc8694f9afc", "node_id": "15860c56-b6de-4876-ab87-124c855b4410", "name": "合同助手01", "status": "offline", "runtime_version": "0.1.0", "protocol_version": "1.0", "desired_version_id": "82b9be46-27db-4a84-8ed6-0…` |
