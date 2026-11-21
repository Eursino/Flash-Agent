# 修复日志 · 企微 3 MAJOR 复审问题（含 8 MINOR 批）· 收尾

- **任务**：t_163dcac0（主体修复，会话崩溃）→ **t_6254ed48**（新会话接力收尾）
- **复审来源**：`docs/code_review_report_backend_20261121_r1.md` §6.2 / §8（3 MAJOR + 8 MINOR + 4 INFO）
- **代码位置**：`backend/flash-agent-backend`（分支 `main`）
- **日期**：2026-11-21
- **状态**：3 MAJOR 全部闭环；8 MINOR 全部闭环；全量 pytest 556 项 0 失败；E2E 44 PASS；OpenAPI 与项目级契约逐字节一致

> 本卡纪律：**主体实现在 `d9c1ab0` 已入库，本卡禁止重写**。本卡只做「MINOR 覆盖核对 + 补测 + 变异验证 + 回归取证 + 契约说明 + 日志」。

---

## 0. commit 表（本卡新增）

| commit | 类型 | 内容 |
|---|---|---|
| `f004fae` | fix | 复审 MINOR 批次（NaN 拒绝 / 通道命令同步 / last_good 探测移出写事务 / 状态清零等；含前序会话崩溃前 7 个未提交文件的检查点） |
| `8546af8` | fix | MINOR-02 端点校验口径统一并指名出错字段 + 部署文档同步 |
| `01af2d4` | test | MINOR-07 陈旧 `last_error` 清零回归 + E2E 证据刷新 |
| `d9e2598` | test | MINOR-08 补「驱动忙等不超过写闸预算」不变式用例 |

主体修复（前序卡）：`d9c1ab0`（MAJOR-01/02/03 + MINOR 主体）。

---

## 1. MAJOR 核销

### MAJOR-01 · 长连接传输层未对齐真实企微智能机器人协议 → ✅ 闭环

**根因**：`transports.py` / `wecom.py` 原用自定义 JSON 帧（`hello` / `{"type":"message"}` / `{"type":"ack"}` / `{"type":"ping"}` + `Authorization: Bearer`），与仓库内 `mocks/mock_wecom.py` 完全同源 → 集成测试全绿但真实网关大概率不通（自洽 mock，无法证伪）。

**改法**（`d9c1ab0`，未重写）：
- 新增 `runtime/channels/wecom_protocol.py`：帧构造/解析、`headers.req_id` 关联、`aibot_msg_callback` → `InboundMessage` 的消息体映射（尾帧在 `body`）。
- 新增 `WeComBotTransport`：`aibot_subscribe`（bot_id + secret）鉴权 → `cmd=ping` 心跳（连续丢 ack 判死）→ 回调按**原 req_id** 回 `aibot_respond_msg` → `aibot_send_msg` 主动发送；`disconnected_event` 被同 bot 新连接踢下线后**不重连**。
- `mocks/mock_wecom.py` 重写为**协议级** mock：校验 `bot_id`/`secret`、拒绝未知 req_id（40003）、缺 `headers.req_id` 拒帧、同 bot 互踢、心跳静默可配。

**验证**（`tests/test_wecom_runtime_wiring.py`）：
`test_inbound_callback_responds_with_original_req_id`、`test_protocol_frame_sequence_and_header_req_id`、`test_mock_rejects_frame_without_headers_req_id`、`test_mock_rejects_subscribe_without_credentials`、`test_wrong_credential_is_rejected_by_subscribe`、`test_heartbeat_ack_loss_triggers_reconnect`、`test_duplicate_bot_connection_is_kicked_and_does_not_reconnect`、`test_transport_rejects_respond_with_unknown_req_id`、`test_transport_send_message_and_heartbeat`、`test_outbound_send_over_long_connection_uses_aibot_send_msg`、`test_official_gateway_requires_secret`。
**变异验证见 §3**（两处故意改错均被上述用例捕获）。

> 说明：真实企微网关连线仍属**部署后 R2**（需真实凭据，本卡禁止）。本次闭环口径是「协议实现与协议级 mock 对齐官方 SDK 帧格式，且实现错误能被测试证伪」。

### MAJOR-02 · channels 全局下发，多 Runtime 重复建连同一 bot → ✅ 闭环

**根因**：`channels_section()` 取 `select(Channel)` 全表，`Channel` 无归属字段；每台 Runtime 会把所有 wecom 通道实例化 → 同 `bot_id` 双连接被企微互踢 → 无限重连风暴。

**改法**（`d9c1ab0` + `f004fae`）：
- `fa_channels.runtime_id`（可空）+ 迁移 `0006_channel_runtime_scope`（单 Runtime 部署自动回填）。
- `config_service.channels_section(db, runtime_id)` 只下发命中项；历史 NULL 归属仅由**兜底承接 Runtime**（`legacy_channel_owner`）接收，其它 Runtime 绝不下发。
- 写入侧：`_assert_bot_id_available` → 同一 `bot_id` 二次登记 **409 `CHANNEL_BOT_CONFLICT`**；`_resolve_channel_runtime_scope` → 显式指定不存在 **404 `RUNTIME_NOT_FOUND`**、存在多个 Runtime 且未指定 **400 `CHANNEL_RUNTIME_REQUIRED`**、0 个 Runtime 留空、恰好 1 个自动归属（单 Runtime 行为不回归）。
- `readiness_service` 按归属判定 `wecom_ws` 能力并要求「有归属通道的 Runtime 才声明」；未归属通道给出提示而非误报。
- 控制面通道命令优先下发到**归属 Runtime**（`console/control/handlers.py` + `hub.py`）。

**验证**：`tests/test_channels_scope_limits.py`（归属过滤、未归属承接、多 Runtime 未指定 400、能力按归属判定）、`tests/test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime`。

### MAJOR-03 · 通道数无写入侧上限 → 第 17 个通道让配置下发整体 409 → ✅ 闭环

**根因**：生效配置 schema `channels.maxItems = 16`，但 `create_channel` 无数量限制：17 个通道全部 201 后 `validate_effective_config()` 失败 → `CONFIG_FETCH` 抛 **409 `CONFIG_INVALID`**，该 Runtime 所有配置应用/回滚被卡死。

**改法**（`f004fae`）：`resource_service.create_channel` 用 **`MAX_CHANNELS`（`shared/protocols/config_schema.py`）同源常量**计数，达上限 **400 `CHANNEL_LIMIT_EXCEEDED`**。

**验证**：`tests/test_channels_scope_limits.py`（`MAX_CHANNELS == 16` 且等于 schema `maxItems`；16 条通过并 `validate_effective_config` legal；第 17 条 400）。

---

## 2. MINOR 逐条（8/8 闭环）

| ID | 结论 | 落点 | 回归用例 |
|---|---|---|---|
| MINOR-01 NaN 数值设置 → 500 | ✅ | `channel_schema._coerce_number/_check_range` 显式拒绝 NaN/±Inf | `test_wecom_runtime_wiring.py::test_non_finite_number_setting_is_400`（400 `INVALID_CHANNEL_SETTING`） |
| MINOR-02 文档端点示例按现行契约必 400 | ✅ | `8546af8`：`url_validator` 增键名入参、文案统一 `long_connection_url 必须是 ws/wss URL`、`url_policy.validate_channel_endpoint_url` 400 首段即字段名；部署文档 §4.1/§4.2 示例改 `wss://openws.work.weixin.qq.com` 并补口径说明 | `test_long_connection_url_requires_ws_scheme_with_named_field`（https/http 均 400 且指名字段；wss 按文档示例 201） |
| MINOR-03 `approve()` 无原子 claim → 并发重复执行 | ✅ | `wecom.py`：`decide` 后**先 `approvals.claim()` 领取执行权**，失败按 `already_decided/already_executed/in_progress` 幂等回执；`mark_executed` 在 await 之后 | `test_wecom_channel.py::test_concurrent_approve_executes_only_once` |
| MINOR-04 last_good 探测在写事务内做网络 I/O | ✅ | `config_service`：预检结果 `LastGoodPreflight` 在**写闸之外**算好（`hub.py`/`handlers.py` 带进处理器），热路径不再在写事务内探测 | `tests/test_minor04_last_good_preflight.py`（新增 142 行） |
| MINOR-05 通道默认值双源 | ✅ | `WeComConfig.from_settings()` 先 `apply_channel_defaults("wecom", settings)`，默认值只来自契约源 | `test_channel_settings_contract_covers_adapter_fields`（适配器键集合 == 契约非 deprecated 键；默认值断言） |
| MINOR-06 `wecom_ws`/`channels` 能力无条件声明 | ✅ | `runtime/service.py::_capabilities()`：仅装配 `ChannelManager` 时声明，未装配时从基线剔除 | `test_capability_absent_when_channel_manager_not_assembled` |
| MINOR-07 重连成功不清 `last_error` | ✅ | `wecom.py:536`（订阅/连接成功即清零）+ `manager.py:340`（链路活着不展示上一轮错误） | `test_successful_reconnect_clears_stale_last_error`（`01af2d4`；变异：同时移除两层清零 → 该用例失败，已还原） |
| MINOR-08 驱动忙等下限 250ms > 写闸预算下限 100ms | ✅ | `console/db/base.py`：`MIN_WRITE_GATE_TIMEOUT_MS` 与 `DRIVER_BUSY_TIMEOUT_MS` 对齐为 250ms（预算不可配到单次忙等之下） | `d9e2598`：`test_busy_timeout_never_exceeds_gate_budget`（常量不变式 + 1/100/249/250/6000/600000 取值路径均满足 `sqlite_busy_timeout_ms() <= 写闸预算`） |

INFO-01..04 未在本卡处理（复审报告已注明「非本轮引入 / 建议专项」），不扩大范围。

---

## 3. 变异验证（证明协议级测试不是自洽摆设）

| # | 变异（故意改错） | 期望 | 实测 |
|---|---|---|---|
| 1 | `runtime/channels/transports.py::respond()` 不再用**原回调 req_id**，改为新生成 req_id | 协议级用例失败 | **3 failed**：`test_inbound_callback_responds_with_original_req_id`、`test_duplicate_callback_is_not_reprocessed`、`test_protocol_frame_sequence_and_header_req_id`（其余 2 passed）→ 已 `git checkout` 还原 |
| 2 | `mocks/mock_wecom.py` 放过缺失 `headers.req_id` 的帧（`if False and not header_req_id`） | mock 严格性用例失败 | **1 failed**：`test_mock_rejects_frame_without_headers_req_id`（3 passed）→ 已还原 |

证据：`docs/evidence/wecom_major_20261121/mutation.log`、`mutation2.log`；还原后 `git status` 干净（工作树仅证据文件变更）。

---

## 4. 回归证据（分开跑，输出重定向后摘要）

| 项 | 命令 | 结果 | 证据 |
|---|---|---|---|
| 全量 pytest | `.venv/bin/python -m pytest -o addopts="" --junitxml=…/junit_full.xml` | **556 tests / 0 failures / 0 errors / 1 skipped**（`339.65s`，EXIT=0） | `docs/evidence/wecom_major_20261121/pytest_full.log`、`junit_full.xml` |
| E2E（story） | `.venv/bin/python -m tests.e2e.run_story` | **44 `[PASS]` / 0 `[FAIL]` / `RESULT: PASS`**（EXIT=0） | `docs/evidence/wecom_major_20261121/e2e.log` + `tests/e2e/artifacts/e2e_story_evidence.{json,md}`（本卡刷新并入库） |
| 写闸用例（含 MINOR-08） | `pytest tests/test_write_gate_config.py` | 22 passed（EXIT=0） | `docs/evidence/wecom_major_20261121/gate.log` |
| 契约 | `scripts/export_openapi.py --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json` | 79 paths；项目级与仓库副本 `cmp` **逐字节一致** | `docs/evidence/wecom_major_20261121/openapi.log` |

---

## 5. 契约变更逐条说明（前端对齐依据）

统一错误信封不变：`{error: {code, message, details?}, request_id}`；OpenAPI 只列 `201/422`，业务错误码在 `error.code` 里读（下表）。

### 5.1 新增字段（MAJOR-02）

| 位置 | 字段 | 类型 | 说明 |
|---|---|---|---|
| `ChannelCreate` | `runtime_id` | `string \| null`，≤64 | 通道归属的 Runtime |
| `ChannelPatch` | `runtime_id` | `string \| null`，≤64 | 可改归属（改后重新校验 bot 冲突） |
| `ChannelOut` | `runtime_id` | `string \| null` | 只读回显 |

`runtime_id` 的写入侧解析规则（**前端必须据此做表单校验**）：

| 请求 | 服务端行为 |
|---|---|
| 显式给出、Runtime 存在 | 归属该 Runtime |
| 显式给出、Runtime 不存在 | **404 `RUNTIME_NOT_FOUND`** |
| 未给出，系统内 **0** 个 Runtime | 归属留空（`null`，开发/测试期） |
| 未给出，系统内**恰好 1** 个 Runtime | 自动归属该 Runtime（单 Runtime 部署不回归） |
| 未给出，系统内 **>1** 个 Runtime | **400 `CHANNEL_RUNTIME_REQUIRED`**（必须显式选择） |

### 5.2 新增/变化的错误码

| 场景 | 状态码 | `error.code` |
|---|---|---|
| 同一 `bot_id` 已被其它通道占用（含跨 Runtime） | 409 | `CHANNEL_BOT_CONFLICT`（message 带占用通道名与 runtime） |
| 通道总数达上限 16（与生效配置 `channels.maxItems` 同源） | 400 | `CHANNEL_LIMIT_EXCEEDED` |
| 创建/更新未指定 runtime 且存在多个 Runtime | 400 | `CHANNEL_RUNTIME_REQUIRED` |
| 设置含未知键 / 类型或范围非法 / NaN·±Inf | 400 | `INVALID_CHANNEL_SETTING`（message 指名键名） |
| 端点 scheme 非法（如 `long_connection_url=http(s)://…`） | 400 | `INVALID_URL`（message 首段即字段名，如 `long_connection_url 必须是 ws/wss URL`） |
| 通道所属 Runtime 控制连接不在线 | 503 | `CHANNEL_RUNTIME_OFFLINE` |
| 通道命令等待 Runtime 回执超时 | 504 | `CHANNEL_COMMAND_TIMEOUT` |
| Runtime 回执失败 | 502 | `CHANNEL_COMMAND_FAILED`（或 Runtime 自带码） |

### 5.3 端点取值口径

- `long_connection_url`：**只允许 `ws` / `wss`**（`x-allowed-schemes`），留空=不做长连接仅出站；官方示例 `wss://openws.work.weixin.qq.com`。
- `outbound_url`：`http(s)`，SSRF 拒止链路本地/云元数据地址（`169.254.0.0/16` 等 → 400）。
- `reconnect_max_seconds`：**1～30**（需求硬上限 30s，31 在 POST/PATCH 均 400）。
- `heartbeat_seconds`：5～120（默认 15）。
- `settings-schema` 的契约扩展：`GET /api/v1/channels/settings-schema` 的 operation 级扩展键为 **`x-channel-settings-contract`**；wecom 共 **15 个键 = 13 个有效键 + 2 个 deprecated**（`app_id`/`agent_id` 为 `deprecated=true` 的历史键，不生效，前端按 13 个有效键开发；MINOR-10 口径修正）。

### 5.4 生效配置语义变化（MAJOR-02，**影响前端展示**）

`GET /config:effective` 的 `body.channels` 现在**只包含归属该 Runtime 的通道**（加历史未归属、且该 Runtime 为兜底承接者时）。此前是全局全量。前端在「某 Runtime 视图」下看到通道数变少属预期；管理面列表 `GET /api/v1/channels` 仍是全量（含 `runtime_id`）。

### 5.5 通道命令端点

`POST /api/v1/channels/{id}/{connect|test|send}`、`GET /api/v1/channels/{id}/status`：`CHANNEL_COMMAND` 同步执行后 ACK，返回真实投递/连接结果；`ChannelCommandOut` 保留扩展字段（`connect`/`delivery`/`result`/`channels`/`channel`/`runtime_id` 等），前端不要按固定 5 字段解析。

---

## 6. 纪律声明

- **未 push**（全部 commit 留在本地 `main`）。
- **未重写 `d9c1ab0` 主体实现**：本卡改动仅「补一条测试（`d9e2598`）+ 证据 + 本日志」。
- **未使用任何真实企微凭据、未建立真实连接**：变异/回归全部走仓库内协议级 mock。
- 未扩大范围：INFO-01..04 与 R2 真实连线不在本卡。
- 无遗留容器/临时服务；临时产物只在 `~/.hermes` scratch，仓库仅新增 `docs/evidence/wecom_major_20261121/` 证据与 E2E artifacts 刷新。
