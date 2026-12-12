# DEF-008 企微 Runtime 接线 — 后端修复日志

- 任务：t_f8d2eae6（P1，测试 R1 DEF-008）
- 日期：2026-11-21
- 范围：企微长连接真正接入 Runtime（不动其他缺陷）
- 基线 commit：`199a9b8`（崩溃前成果，已保留）→ 本轮 `42a23b8`、`0342603`、`3f8e2f6`
- 未 push（按纪律）

## 1. 缺陷与根因

测试报告 DEF-008：企微通道**仅库级实现、未接线**——runtime 只 re-export 适配器，
`config:effective` 不含 `channels`，无 `wecom_ws` 能力，无出站/连接端点。

根因是「配置源 / 契约 / 运行时」三段断层：Console 的 Channel 资源表没有进入生效配置，
Runtime 没有通道管理器消费它，控制面也没有通道命令类型。DEF-009（设置键漂移）同源。

## 2. 修复内容（按验收项）

### 2.1 Runtime 接线（`config:effective` → 实例化 → 调度）

| 验收点 | 实现 | 取证 |
| --- | --- | --- |
| channels 进生效配置 | `config_service.channels_section()` → `effective_config_detail()` 强制覆盖/剔除 `channels` 段；只含配置形态 + SecretRef 引用，无密钥明文 | `test_channels_enter_effective_config_without_plaintext`、`test_effective_config_schema_accepts_channels` |
| 启动即恢复长连接 | `runtime/service.py` lifespan 调 `channel_manager.apply_config(effective_config)` | `test_runtime_service_bootstraps_channels_from_applied_config`（真实 uvicorn mock，连接数 1，关闭后归 0） |
| 配置应用即收敛 | `control_client` 配置应用成功后 `channel_manager.apply_config(body)`；按设置指纹增/改/删 | `test_config_change_rebuilds_connection_and_removal_stops` |
| 连接/心跳 15s | `WeComLongConnection` 空闲超过 `heartbeat_seconds`（默认 15）发 ping，失败判链路死 | `test_manager_connects_heartbeats_and_reconnects`（1s 缩短观测 ping/pong）、契约默认值 15 |
| 断线重连退避 ≤30s | 指数退避 1→2→4…，上限 `min(reconnect_max_seconds, 30)`；契约层拒绝 >30 | `test_manager_reconnect_backoff_is_capped`、`test_reconnect_backoff_never_exceeds_hard_cap` |
| 去重 TTL | `DedupeStore` 持久化 `msg_id` + TTL（默认 300s），重复不重复响应/不重复写 | `test_duplicate_message_is_not_reprocessed`、`test_duplicate_message_is_deduplicated` |
| capabilities wecom_ws | Runtime `control_client` 声明 `wecom_ws`+`channels`；`/ready` 暴露 capabilities 与通道状态 | `test_runtime_declares_wecom_ws_capability` |
| readiness 不再误报 | `CAPABILITY_WECOM_MISSING` 仅当 Runtime 确实未声明时出现 | `test_channels_enter_effective_config_without_plaintext`（两种情况都断言） |

### 2.2 出站与测试端点（契约入 OpenAPI）

已注册（`console/api/routes/resources.py`）：

- `GET  /api/v1/channels/{channel_id}/status` — 长连接/心跳/重连/去重/凭据就绪运行态
- `POST /api/v1/channels/{channel_id}/connect` — 建立/确认长连接（同步等 Runtime 回执）
- `POST /api/v1/channels/{channel_id}/test` — 连接 + 投递测试消息
- `POST /api/v1/channels/{channel_id}/send` — 出站发送，按 `max_segment_chars` 分段
- `GET  /api/v1/channels/settings-schema` — 设置契约权威声明

命令经控制面 `CHANNEL_COMMAND` 同步下发并回传 Runtime 真实结果；Runtime 未连上即
`502 CHANNEL_*_FAILED`，未在线 `503 CHANNEL_RUNTIME_OFFLINE`，超时 `504`——不假装成功。

取证：`test_openapi_documents_channel_command_contract`（OpenAPI 路径断言）、
`test_console_channel_commands_dispatch_to_runtime`（FakeHub 捕获 `CHANNEL_COMMAND`，
断言 action/text/user_id 原样下发、segments 回传）。

### 2.3 入站链路

帧 → `WeComChannel.handle`（白名单/`@` 触发/会话隔离/ack）→ `FlashRunner`（Session
`runtime|wecom|user|chat`）→ 按 `max_segment_chars` 分段 → 回帧 ack（含 segment 数、
trace_id、approval_id）。写类任务在 `write_approval_required=true` 时挂起，审批后只执行一次。

取证：`test_inbound_runs_through_runner_and_splits_segments`、
`test_write_task_requires_approval_then_executes_once`、`test_ack_and_segmented_reply_preserve_content`。

### 2.4 凭据

BotSecret 只从 `secret_env` 指定环境变量读取（SecretRef 注入点）；未注入则
`credential_missing` 且**不建连**；日志只出现 `secret_env`/`secret_ref_name`。
`test_missing_credential_blocks_long_connection`、`test_credential_from_env_is_used_but_never_exposed`。
**本轮未使用真实企微凭据连接**（按 lead 指令，真实连线留待部署后测试 R2）。

## 3. 契约变更（前端对齐权威声明）

### 3.1 变更点

1. 新增 `GET /api/v1/channels/settings-schema` 响应体，整份契约同时以
   `x-channel-settings-contract` 内联进 OpenAPI 文档（无需起服务即可拿到键表）。
2. 重新导出项目级契约 `docs/contracts/openapi.json`（79 paths，含 5 个通道端点与
   `x-channel-settings-contract`），前端可直接据此对齐；同时修正 `scripts/export_openapi.py`
   文档中的输出路径（项目根为 `../../docs/contracts/openapi.json`）。
2. `reconnect_max_seconds` 范围由 `1~300` 收紧为 **`1~30`**（需求 WC-002 硬上限）；
   >30 现在返回 `400 INVALID_CHANNEL_SETTING`。运行期另有 30s 夹紧，历史配置大值也不会突破。
3. `app_id` / `agent_id` 标记 `deprecated: true`（长连接模式不消费，仅为兼容旧配置保留）。
   白名单与 `WeComConfig` 现在**双向**对齐：非 deprecated 键集合 == 适配器可配键集合。
4. 未知键行为不变：`400 INVALID_CHANNEL_SETTING`，message `未知设置: ['<key>']`。
5. 项目级导出契约 `docs/contracts/openapi.json` 已重新生成（79 paths），前端可直接对齐。

### 3.2 wecom 设置键表（类型 / 默认值 / 范围）

| 键 | 类型 | 默认值 | 范围/约束 |
| --- | --- | --- | --- |
| `bot_id` | string | `""` | ≤128 |
| `app_id` | string | `""` | ≤128，**deprecated** |
| `agent_id` | string | `""` | ≤128，**deprecated** |
| `long_connection_url` | endpoint | `""` | ws/wss，≤500；空=不做长连接 |
| `outbound_url` | endpoint | `""` | http/https，≤500；空=走长连接回帧 |
| `secret_env` | string(secret) | `FA_WECOM_BOT_SECRET` | ≤64，SecretRef 注入点名 |
| `allowed_users` | string[] | `[]` | ≤500 项，单项 ≤128 |
| `allowed_groups` | string[] | `[]` | ≤500 项，单项 ≤128 |
| `require_mention` | boolean | `true` | 群聊需 @ 机器人 |
| `ack_message` | string | `""` | ≤200 |
| `max_segment_chars` | integer | `1200` | 100~4096 |
| `write_approval_required` | boolean | `true` | 写任务审批 |
| `dedupe_ttl_seconds` | integer | `300` | 30~86400 |
| `reconnect_max_seconds` | number | `30.0` | **1~30** |
| `heartbeat_seconds` | number | `15.0` | 5~120 |

### 3.3 通道命令请求/响应

`ChannelCommandRequest`（test/send）：`text`(≤8000)、`chat_type`(`single`|`group`)、
`chat_id`(≤128)、`user_id`(≤128)、`timeout_seconds`(1~60，默认 15)。
`send` 约束：`text` 必填；`single` 需 `user_id`；`group` 需 `chat_id`。

响应统一 `{ok, action, channel_name, runtime_id, channel|channels, delivery, segments,
result, error_code, message}`（`ChannelCommandOut`，允许扩展字段）。

## 4. 验证结果（真实执行）

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 通道专项 | `.venv/bin/python -m pytest tests/test_wecom_runtime_wiring.py tests/test_wecom_channel.py tests/test_console_api.py -o addopts=""` | **45 passed** |
| 全量 pytest | `.venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/full_wc.xml` | **515 passed, 1 skipped, 0 failed**（516 collected，345.9s，EXIT=0） |
| E2E | `.venv/bin/python -m tests.e2e.run_story` | **44 [PASS] / 0 [FAIL]，RESULT: PASS，EXIT=0** |

mock_wecom 为仓库内真实 WebSocket 服务（进程内 uvicorn），覆盖连接/心跳/重连/去重/
入站→Runner→分段/写审批/出站两形态/凭据缺失。**未连接真实企微**。

入站端到端（真实机器人）标注：**待部署后由测试 R2 执行 + 人类配合**，本任务不作为完成条件。

## 5. 变更文件

- `shared/protocols/channel_schema.py`：契约源；`reconnect_max_seconds` 1~30、`deprecated` 标记
- `shared/protocols/config_schema.py`：`channels` 段 schema
- `console/services/config_service.py`：channels 进 effective
- `console/services/resource_service.py`、`console/services/url_policy.py`：写入校验与 URL 策略
- `console/api/routes/resources.py`：5 个通道端点 + OpenAPI 契约扩展
- `console/api/schemas.py`：命令/契约响应模型（含 `deprecated`）
- `runtime/channels/{manager,transports,wecom,__init__}.py`：实例化/调度/心跳/重连/去重/审批/出站
- `runtime/{service,control_client}.py`：启动恢复、能力声明、CHANNEL_COMMAND、组件健康
- `mocks/mock_wecom.py`：协议级 mock
- `tests/test_wecom_runtime_wiring.py`、`tests/test_wecom_channel.py`：23 + 9 例

## 6. 本轮 commit

| SHA | 说明 |
| --- | --- |
| `42a23b8` | 重连退避硬上限 30s + OpenAPI 内联 settings 契约 |
| `0342603` | Console→Runtime 通道命令下发取证 + OpenAPI 契约断言 |
| `3f8e2f6` | app_id/agent_id 契约标注 deprecated，白名单与适配器双向对齐 |
| `07eb297` | 重新导出项目级 OpenAPI 契约（79 paths）并修正导出脚本路径 |

## 7. 纪律声明

- 未 push；未使用真实企微凭据从开发宿主机连接；未伪造结果。
- 未新建容器/镜像；仅临时 SQLite 探针文件位于 profile scratch，未污染仓库。
- 范围仅企微接线，未改动其他缺陷修复。
