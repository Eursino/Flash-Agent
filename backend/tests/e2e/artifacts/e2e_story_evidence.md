# FlashAgent M2 第一条端到端故事 · 运行证据

- 开始：2026-11-19T12:01:10Z
- 结束：2026-11-19T12:01:14Z
- 结论：PASS

## 步骤

| 步骤 | 状态 | 时间 |
|---|---|---|
| Console 启动（SQLite 迁移 + 管理面 + Mock LLM/MCP） | ok | 2026-11-19T12:01:11Z |
| 创建并发布公司默认配置（三级继承第 1 层） | ok | 2026-11-19T12:01:11Z |
| Console 创建一次性注册 Token（Node + Runtime） | ok | 2026-11-19T12:01:11Z |
| 启动 Node Supervisor 与 Runtime 容器 | ok | 2026-11-19T12:01:11Z |
| 创建 partial 层模板（继承验证） | ok | 2026-11-19T12:01:11Z |
| 修改 max_model_calls 并发布新版本 | ok | 2026-11-19T12:01:11Z |
| Runtime 本地执行并写入 Session（断连可用性预演） | ok | 2026-11-19T12:01:12Z |
| E2E 故事完成 | ok | 2026-11-19T12:01:14Z |

## 断言

| 断言 | 结果 | 详情 |
|---|---|---|
| Runtime 自动注册并 Online | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T12:01:11.475189Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Node Online | PASS | `[{"id": "393696d0-c609-437c-a10e-a4250c1e63a2", "name": "node-e2e-1", "host_label": "", "status": "online", "version": "0.1.0", "protocol_version": "1.0", "last_seen_at": "2026-11-19T12:01:11.609388Z", "created_at": "2026-11-19T12:01:11.323…` |
| 初始配置 applied_version 上报 | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T12:01:11.475189Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Runtime 上报 CONFIG_APPLIED 且版本一致 | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T12:01:12.206174Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 本地有效配置 max_model_calls=3 | PASS | `{"applied_version_id": "20cae6fa-02cd-4cc1-8a47-c71e4768ea23", "applied_version_no": 1, "applied_sha256": "1f33a6a4b28e75eeab34fcdeb3e30f543d9034a563bfd91780fb419e70687d3c", "applied_at": "2026-11-19T12:01:12.192781Z", "change_class": "hot_…` |
| desired/applied 对账 in_sync | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "desired_version_id": "20cae6fa-02cd-4cc1-8a47-c71e4768ea23", "applied_version_id": "20cae6fa-02cd-4cc1-8a47-c71e4768ea23", "last_good_version_id": "20cae6fa-02cd-4cc1-8a47-c71e4768ea23…` |
| last_good 缓存已更新 | PASS | `"20cae6fa-02cd-4cc1-8a47-c71e4768ea23"` |
| Agent 测试通过 | PASS | `{"id": "74d4fea1-c792-4e7c-bf79-acc99c483965", "runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "level": "agent_e2e", "level_label": "L4 Agent 端到端", "mode": "fast_tool", "status": "succeeded", "metrics": {"stage": "running", "model_cal…` |
| 真实 model_calls == 2 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 11, "ttfv_ms": 11, "total_ms": 57, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:282c920e-a48c-4835-8b57…` |
| 真实 tool_rounds == 1 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 11, "ttfv_ms": 11, "total_ms": 57, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:282c920e-a48c-4835-8b57…` |
| TTFT/TTFV 已采集 | PASS | `{"stage": "running", "model_calls": 2, "tool_rounds": 1, "ttft_ms": 11, "ttfv_ms": 11, "total_ms": 57, "recovery_calls": 0, "prompt_tokens": 43, "completion_tokens": 16, "level": "agent_e2e", "test_session_id": "test:282c920e-a48c-4835-8b57…` |
| Mock LLM 实际调用 2 次 | PASS | `{"calls": 2}` |
| Mock MCP 实际调用 1 次 | PASS | `{"calls": 1}` |
| 测试会话与生产 Session 隔离 | PASS | `"test:282c920e-a48c-4835-8b57-cc3f372f064c:74d4fea1-c792-4e7c-bf79-acc99c483965"` |
| Supervisor 重启成功 | PASS | `{"id": "eeee4a45-fa22-4539-9c39-7ba170113a4b", "runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "node_id": "393696d0-c609-437c-a10e-a4250c1e63a2", "operation_type": "restart", "status": "succeeded", "phase": "online", "requested_by": "…` |
| 阶段上报 draining | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 stopping | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 starting | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 health_checking | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 阶段上报 online | PASS | `["queued", "dispatched", "draining", "stopping", "starting", "health_checking", "online", "completed"]` |
| 容器确实被停止并启动 | PASS | `{"stop": 1, "start": 2}` |
| 重启后重新 Online | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T12:01:12.857497Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 重启后 applied_version 保留 | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T12:01:12.857497Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| 重启后配置保留（max_model_calls=3） | PASS | `{"applied_version_id": "20cae6fa-02cd-4cc1-8a47-c71e4768ea23", "applied_version_no": 1, "applied_sha256": "1f33a6a4b28e75eeab34fcdeb3e30f543d9034a563bfd91780fb419e70687d3c", "applied_at": "2026-11-19T12:01:12.192781Z", "change_class": "hot_…` |
| 重启后 Session 保留 | PASS | `{"messages": [{"content": "记住：合同编号 TEST-001", "role": "user"}, {"content": "这是 Mock LLM 的回答：已收到你的请求。", "role": "assistant"}], "session_key": "session-e2e-1", "updated_at": "2026-11-19T12:01:12.538977Z"}` |
| AT-009 同一 Idempotency-Key 返回既有 Operation | PASS | `{"status": 200, "body": "{\"data\":{\"id\":\"eeee4a45-fa22-4539-9c39-7ba170113a4b\",\"runtime_id\":\"282c920e-a48c-4835-8b57-cc3f372f064c\",\"node_id\":\"393696d0-c609-437c-a10e-a4250c1e63a2\",\"operation_type\":\"restart\",\"status\":\"suc…` |
| AT-009 未重复执行重启 | PASS | `{"stop_count": 1, "before": 1}` |
| AT-002 一次性 Token 重放被拒绝 | PASS | `{"status": 409, "body": "{\"error\":{\"code\":\"ENROLLMENT_CONSUMED\",\"message\":\"注册令牌已被使用\",\"details\":{}},\"request_id\":\"f6de9a0f37594d15a0a44a4761f07598\"}"}` |
| AT-011 Console 断连期间 Runtime 继续服务 | PASS | `{"succeeded": true, "model_calls": 1}` |
| AT-011 断连期间使用 last_good 配置 | PASS | `{"applied_version_id": "20cae6fa-02cd-4cc1-8a47-c71e4768ea23", "applied_version_no": 1, "applied_sha256": "1f33a6a4b28e75eeab34fcdeb3e30f543d9034a563bfd91780fb419e70687d3c", "applied_at": "2026-11-19T12:01:12.192781Z", "change_class": "hot_…` |
| AT-011 Console 恢复后 Runtime 自动重连 | PASS | `{"runtime_id": "282c920e-a48c-4835-8b57-cc3f372f064c", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T12:01:14.060728Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Runtime 掉线后控制面标记 offline | PASS | `{"id": "282c920e-a48c-4835-8b57-cc3f372f064c", "node_id": "393696d0-c609-437c-a10e-a4250c1e63a2", "name": "合同助手01", "status": "offline", "runtime_version": "0.1.0", "protocol_version": "1.0", "desired_version_id": "20cae6fa-02cd-4cc1-8a47-c…` |
