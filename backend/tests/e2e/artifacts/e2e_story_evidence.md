# FlashAgent M2 第一条端到端故事 · 运行证据

- 开始：2026-11-19T11:04:00Z
- 结束：2026-11-19T11:04:57Z
- 结论：FAIL

## 步骤

| 步骤 | 状态 | 时间 |
|---|---|---|
| Console 启动（SQLite 迁移 + 管理面 + Mock LLM/MCP） | ok | 2026-11-19T11:04:02Z |
| 创建并发布公司默认配置（三级继承第 1 层） | ok | 2026-11-19T11:04:17Z |
| Console 创建一次性注册 Token（Node + Runtime） | ok | 2026-11-19T11:04:17Z |
| 启动 Node Supervisor 与 Runtime 容器 | ok | 2026-11-19T11:04:17Z |
| 创建 partial 层模板（继承验证） | ok | 2026-11-19T11:04:37Z |
| 修改 max_model_calls 并发布新版本 | ok | 2026-11-19T11:04:37Z |
| E2E 故事失败 | failed | 2026-11-19T11:04:57Z |

## 断言

| 断言 | 结果 | 详情 |
|---|---|---|
| Runtime 自动注册并 Online | PASS | `{"runtime_id": "8d43df16-dcd7-43aa-9d5d-55b4146432b5", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:04:17.882504Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| Node Online | PASS | `[{"id": "0f5e50cd-c940-4e6b-a922-a28dfaea8d80", "name": "node-e2e-1", "host_label": "", "status": "online", "version": "0.1.0", "protocol_version": "1.0", "last_seen_at": "2026-11-19T11:04:17.852136Z", "created_at": "2026-11-19T11:04:17.554…` |
| 初始配置 applied_version 上报 | PASS | `{"runtime_id": "8d43df16-dcd7-43aa-9d5d-55b4146432b5", "status": "online", "control_connected": true, "last_seen_at": "2026-11-19T11:04:17.882504Z", "runtime_version": "0.1.0", "capabilities": ["flash", "mcp", "config_two_phase", "telemetry…` |
| E2E 故事无异常 | FAIL | `["  File \"/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/lib/python3.13/site-packages/httpx/_client.py\", line 1694, in _send_handling_redirects", "    response = await self._send_single_request(request)", "              …` |
