# 代码审查报告 · FlashAgent 后端 · 企微 3 MAJOR 修复复审（R2）

- **任务**：`t_51aa4711`（复审 `code_review_report_backend_20261121_r1.md` 判 false 的 3 MAJOR + 8 MINOR 修复）
- **审查对象**：`/opt/data/projects/flash-agent/backend/flash-agent-backend` @ `a107efe`（工作树 clean，未 push）
- **审查范围**：`20ab0bc..a107efe`（`d9c1ab0` 主体 + `f004fae`/`8546af8`/`01af2d4`/`d9e2598` + `a107efe` 收尾日志）
- **审查人**：backend_reviewer（唯一 worker）
- **审查时间**：2026-11-21T09:20Z ~ 09:55Z
- **结论**：**approved = true** —— 0 BLOCKER / **0 未闭环 MAJOR**（3/3 闭环）/ 8 MINOR 全部核销 / **2 个新 MINOR** / 2 个新 INFO。
  R2 真实机器人连线仍须部署后用真实凭据执行；本轮结论是"协议实现与官方 SDK 同构 + 修复点全部实测通过"，不是"真实网关已连通"。

> 只审查，未修改产品代码。4 处变异为临时改错，均已在同一分钟内 `git checkout` 还原，
> 最终 `git status` 仅含本报告与证据目录（见 §8）。

---

## 0. 方法与证据（独立验证，不采信自报）

| 手段 | 说明 | 证据 |
|---|---|---|
| 权威协议源 | 官方 `WecomTeam/wecom-aibot-python-sdk`（1.0.1）与 `WecomTeam/aibot-node-sdk`（1.0.6）源码逐字段对照；网关 TLS 证书核对 | `docs/evidence/review_wecom_major_r2/protocol_source.md` |
| 自建 HTTP/DB 探针 | `probe_r2.py`（本次独立编写）：Alembic 升降级、单/多 Runtime 归属、409、生效配置过滤、16/17、CONFIG_FETCH、NaN/端点口径、未认证 401 | `probe_r2.log`（**29/29 PASS**） |
| 变异验证 | 4 处故意改错，验证协议级用例/ mock 可证伪 | `mutation1..4.log`；还原后 clean |
| 并发探针 | 通道数上限 count→insert 窗口：自然 12 线程 + 人为放大窗口两组 | `probe_channel_limit_race*.log` |
| 全量回归 | pytest / E2E / OpenAPI 导出比对，全部输出重定向后读摘要 | `pytest_full.log`、`junit_full.xml`、`e2e.log`、`openapi.log` |
| 协议专项 | `test_wecom_runtime_wiring.py`、`test_wecom_protocol.py`、`test_channels_scope_limits.py`、`test_wecom_channel.py`、`test_minor04_last_good_preflight.py`、`test_write_gate_config.py` | `pytest_targeted.log`（**92 passed**） |

---

## 1. MAJOR-01 · 真实企微智能机器人长连接协议 —— ✅ 闭环

### 1.1 与官方协议逐项核对（不采信"官方 Python SDK 0.1.7"的自述）

官方事实（`WecomTeam` 为企业微信官方组织）：

| 协议点 | 官方 SDK | 本仓库 | 判定 |
|---|---|---|---|
| 专用 ws 网关 | `DEFAULT_WS_URL = wss://openws.work.weixin.qq.com`（Python `ws.py:24` / Node `ws.ts:7`） | `wecom_protocol.py:36`、`transports.py:102` | ✅ |
| 订阅帧 | `cmd=aibot_subscribe`，`headers.req_id`，`body={bot_id, secret}`（`ws.py:174-186`） | `wecom_protocol.py:110-115` | ✅ |
| 订阅 ack | 同 req_id，无 cmd，`errcode/errmsg`；非 0 即鉴权失败 | `transports.py:145-169` 按 req_id 等待，`errcode!=0` → `AuthenticationError` | ✅ |
| 心跳 | `cmd=ping` + `headers.req_id`，同 req_id 回 ack；**连续丢 2 次判死**（`ws.py:89-90`） | `wecom_protocol.py:52/118-122`、`transports.py:247-266` | ✅ |
| 消息回调 | `cmd=aibot_msg_callback`，**消息体在 `body`**（`msgid/aibotid/chatid/chattype/from.userid/create_time/msgtype/text.content`…） | `wecom_protocol.py:191-250`、`wecom.py:138-163` | ✅ |
| 事件回调 | `cmd=aibot_event_callback`，`body.event.eventtype`；`disconnected_event` = 被同 bot 新连接踢下线，**不重连** | `wecom_protocol.py:176-184`、`transports.py:214-221`、`wecom.py:562-567` | ✅ |
| 回包 | `cmd=aibot_respond_msg`，`headers.req_id` **必须是原回调 req_id** | `wecom_protocol.py:125-128`、`transports.py:269-271`、`wecom.py:586-601` | ✅ |
| 主动发送 | `cmd=aibot_send_msg`，`body={chatid,...}`，req_id 客户端生成 | `wecom_protocol.py:131-138`、`transports.py:273-275` | ✅ |
| 回包体 | `msgtype` + 同名对象（`text.content`） | `wecom_protocol.py:141-143`；mock 拒绝缺 `msgtype` | ✅ |

补充证据：

- 网关 `openws.work.weixin.qq.com:443` 的 TLS 证书为 `O=Tencent Technology (Shenzhen) Company Limited, CN=work.weixin.qq.com`（DigiCert），不是仿冒域名。
- 完整对照表与源码行号见 `docs/evidence/review_wecom_major_r2/protocol_source.md`。

### 1.2 mock_wecom 已重写为协议级（可证伪）

`mocks/mock_wecom.py` 现校验：`headers.req_id` 必需（否则 40003）、订阅必须 `bot_id+secret`（否则 40001）、未知 req_id 的 `aibot_respond_msg` 拒绝（40003）、回包必须 `msgtype`/`text` 结构（40000）、同 bot 第二连接互踢、心跳可配置静默、补发用不同 req_id 同 msgid。

**4 处变异验证（本轮独立执行，均被捕获后还原）**：

| # | 故意改错 | 结果 | 证据 |
|---|---|---|---|
| M1 | `transports.respond()` 改用新 req_id（弃原回调 req_id） | **3 failed**（原 req_id 回包 / 去重 / 帧序列） | `mutation1.log` |
| M2 | `subscribe_frame()` body 键 `bot_id→bot`（鉴权字段错位） | **2 failed**（协议帧序列、主动发送+心跳） | `mutation2.log` |
| M3 | mock 放过未知 req_id 的回包 | **1 failed**（`test_transport_rejects_respond_with_unknown_req_id`） | `mutation3.log` |
| M4 | `extract_text()` 不读 `body.text.content`（body 嵌套错） | **2 failed**（真实回调映射、文本抽取） | `mutation4.log` |

→ 协议级测试不是 mock 自洽摆设；改错实现会失败。

### 1.3 错误 / 重连 / 去重路径覆盖

| 路径 | 用例 | 结果 |
|---|---|---|
| 订阅鉴权失败 | `test_wrong_credential_is_rejected_by_subscribe`（AUTHENTICATION_FAILED、clients=0、subscribe_rejected） | ✅ |
| 心跳丢 ack 判死并重连 | `test_heartbeat_ack_loss_triggers_reconnect`（2 次静默 → reconnect → 恢复后重连成功） | ✅ |
| 断线重连清陈旧错误 | `test_successful_reconnect_clears_stale_last_error`（MINOR-07） | ✅ |
| 同 bot 互踢不重连 | `test_duplicate_bot_connection_is_kicked_and_does_not_reconnect`（reconnects=0） | ✅ |
| 重复 msgid 不重复执行 | `test_duplicate_callback_is_not_reprocessed`（1 次回包、runner 1 次） | ✅ |
| 回包未知 req_id | `test_transport_rejects_respond_with_unknown_req_id`（RESPOND_REJECTED） | ✅ |
| 回包结构非法 | `test_mock_rejects_reply_body_without_msgtype` | ✅ |
| 官方网关无密钥 fail-closed | `test_official_gateway_requires_secret`、`test_missing_credential_blocks_long_connection` | ✅ |
| 凭据不泄漏 | `test_credential_from_env_is_used_but_never_exposed`（snapshot 无明文） | ✅ |
| 重连退避上限 30s | `test_reconnect_backoff_never_exceeds_hard_cap`、`test_manager_reconnect_backoff_is_capped` | ✅ |

**判定**：MAJOR-01 闭环。协议实现与官方 SDK 同构、可证伪、错误/重连/去重路径均有真实 WebSocket 用例覆盖。
**边界**：未用真实凭据、未登录真实网关；R2 真实端到端仍属部署后人工项。

---

## 2. MAJOR-02 · Channel 的 Runtime 归属 —— ✅ 闭环

### 2.1 Alembic 可升降级（自建探针，真实 SQLite）

| 步骤 | 观测 | 判定 |
|---|---|---|
| `upgrade head` | `fa_channels.runtime_id` 存在、`user_version=6` | ✅ |
| `downgrade 0005_artifact_status` | 列已移除、`user_version=5`、索引 `ix_fa_channels_runtime_id` 已删 | ✅ |
| 再次 `upgrade head` | 列恢复 | ✅ |

### 2.2 归属与过滤（HTTP 实测）

| 场景 | 实测 | 判定 |
|---|---|---|
| 单 Runtime 不传 `runtime_id` | 201，`runtime_id=rt-only` | ✅ 单 Runtime 不回归 |
| 多 Runtime 未指定 | 400 `CHANNEL_RUNTIME_REQUIRED` | ✅ |
| 指定不存在 Runtime | 404 `RUNTIME_NOT_FOUND` | ✅ |
| 同 `bot_id` 跨 Runtime | 409 `CHANNEL_BOT_CONFLICT`（message 带占用通道与 runtime） | ✅ |
| `GET /runtimes/rt-only/config:effective` | channels 仅 `["wecom-only"]` | ✅ 按 runtime 过滤 |
| `GET /runtimes/rt-second/config:effective` | channels 仅 `["wecom-second"]` | ✅ |
| 历史 NULL 归属 | 仅最早 Runtime 承接，另一台给 `CHANNEL_RUNTIME_UNASSIGNED` 警告（`test_legacy_null_channel_claimed_by_oldest_runtime_only`） | ✅ |
| 通道命令下发 | 优先归属 Runtime，显式指定不一致 409 `CHANNEL_RUNTIME_MISMATCH`（`resources.py:627-662`） | ✅ |
| readiness 能力判定 | 按归属通道判定 `wecom_ws`，未归属只告警（`readiness_service.py:82-103`） | ✅ |

**判定**：MAJOR-02 闭环；多 Runtime 不会再把同一通道下发给两台。

---

## 3. MAJOR-03 · 通道数写入侧上限 —— ✅ 闭环（附并发残余）

| 检查 | 实测 | 判定 |
|---|---|---|
| 常量同源 | `MAX_CHANNELS=16` == `RUNTIME_CONFIG_SCHEMA.channels.maxItems` | ✅ |
| 16 个通道 | 前 16 个 201；`validate_effective_config` legal（errors=[]） | ✅ |
| 第 17 个 | 400 `CHANNEL_LIMIT_EXCEEDED` | ✅ |
| CONFIG_FETCH（满额） | 有期望版本时返回 200，`body.channels=15`（rt-only 归属数），不再 409 `CONFIG_INVALID` | ✅ |
| 归属过滤与上限交互 | 全局 16、rt-only 15、rt-second 1；两台各自生效配置合法 | ✅ |

**并发残余（新 MINOR-09）**：`create_channel` 先 `COUNT(*)` 再插入，两步不在同一写事务内。
自然 12 线程同时创建（15→16 槽位）未复现超限；把窗口人为放大后 **27 条落库**，
`validate_effective_config` 变非法（即原 MAJOR-03 的 409 故障模式可被并发重新触发），
`_assert_bot_id_available` 同样是 count-then-insert（并发下可能出现重复 `bot_id`）。
证据：`probe_channel_limit_race.log`（自然）与 `probe_channel_limit_race_amplified.log`（放大）。
建议：上限与 bot_id 唯一性放进同一 `BEGIN IMMEDIATE` 写事务，或给 `bot_id` 建唯一约束并在冲突时映射 409。

---

## 4. 8 个 MINOR 逐条核销 —— ✅ 8/8

| ID | 核销点 | 独立证据 | 判定 |
|---|---|---|---|
| MINOR-01 NaN→500 | `_coerce_number` 拒绝非有限数；HTTP `heartbeat_seconds="nan"` → 400 `INVALID_CHANNEL_SETTING`（message 指名字段） | `probe_r2.log`；`test_non_finite_number_setting_is_400` | ✅ |
| MINOR-02 文档端点示例必 400 | 文档 §4.2 示例改 `wss://openws.work.weixin.qq.com`；HTTP `https://qyapi...` → 400 `INVALID_URL`，message 首段 `long_connection_url`；`x-allowed-schemes=["ws","wss"]` | `probe_r2.log`；`test_long_connection_url_requires_ws_scheme_with_named_field`；`07_config_secrets.md:269-299` | ✅ |
| MINOR-03 approve 并发重复执行 | `decide` 后 `claim()` 原子领取（同步字典），失败回 `already_decided/already_executed/in_progress`；并发用例只执行 1 次 | `test_concurrent_approve_executes_only_once`；`wecom.py:261-273,436-446` | ✅ |
| MINOR-04 写事务内网络 I/O | Hub 在 `BEGIN IMMEDIATE`/写闸**之前**用只读会话做预检；用例记录探测瞬间 `_WRITE_GATE.locked()==False` 且全程只探 1 次 | `test_minor04_last_good_preflight.py`（2 用例）；`hub.py:278-308` | ✅ |
| MINOR-05 默认值双源 | `WeComConfig.from_settings` 先 `apply_channel_defaults("wecom", ...)`，默认值只来自契约 | `test_channel_settings_contract_covers_adapter_fields`；`wecom.py:90-114` | ✅ |
| MINOR-06 能力无条件声明 | `_capabilities()` 未装配 `ChannelManager` 时从基线剔除 `wecom_ws/channels` | `test_capability_absent_when_channel_manager_not_assembled`；`runtime/service.py:129-138` | ✅ |
| MINOR-07 重连不清 last_error | 连接成功清 `connection.last_error`，状态侧链路活着不展示上轮错误 | `test_successful_reconnect_clears_stale_last_error`；`wecom.py:534-538`、`manager.py:334-341` | ✅ |
| MINOR-08 驱动忙等 > 写闸预算 | `MIN_WRITE_GATE_TIMEOUT_MS = DRIVER_BUSY_TIMEOUT_MS = 250`；`1/100/249/250/6000/600000` 取值均满足 `sqlite_busy_timeout_ms() <= 预算` | `test_busy_timeout_never_exceeds_gate_budget`；`base.py:69-84,412-419` | ✅ |

> 口径说明（新 MINOR-10）：`settings-schema` 的 wecom 是 **15 个键 = 13 个有效 + 2 个 deprecated**；
> 收尾日志 §5.3 写"wecom 有效键 15 个，app_id/agent_id 为 deprecated"自相矛盾，
> 前端应按 13 有效键开发。

---

## 5. 全量回归（本报告作者亲自复跑）

| 项 | 命令/口径 | 结果 | 证据 |
|---|---|---|---|
| 全量 pytest | `.venv/bin/python -m pytest -o addopts="" -q --junitxml=…` | **555 passed / 1 skipped / 0 failed**（556 collected，378.42s，EXIT=0） | `pytest_full.log`、`junit_full.xml` |
| 企微/通道专项 | 6 个测试文件 | **92 passed**（50.92s） | `pytest_targeted.log` |
| E2E | `.venv/bin/python -m tests.e2e.run_story` | **44 `[PASS]` / 0 `[FAIL]` / `RESULT: PASS`**（EXIT=0） | `e2e.log` |
| OpenAPI 导出 | `scripts/export_openapi.py` → 项目级 + 仓库副本 | **79 paths**；`cmp` 三方逐字节一致（新导出 vs 项目级 vs 仓库副本） | `openapi.log` |
| 自建探针 | `probe_r2.py` | **29/29 PASS** | `probe_r2.log` |

E2E 会重写 `tests/e2e/artifacts/*`，复跑后已 `git checkout` 还原（不把时间戳噪声混入审查 commit）。

---

## 6. 契约导出一致性（前端据此对齐）

| 契约点 | OpenAPI 实测 | 判定 |
|---|---|---|
| `ChannelCreate.runtime_id` | `anyOf: [{string, maxLength:64}, null]` | ✅ |
| `ChannelPatch.runtime_id` | 同上（可改归属） | ✅ |
| `ChannelOut.runtime_id` | `string \| null`（响应回显） | ✅ |
| `GET /channels/settings-schema` | operation 级 `x-channel-settings-contract` 存在；wecom 15 键（13 有效 + 2 deprecated）；`long_connection_url` `x-allowed-schemes=["ws","wss"]` | ✅ |
| `GET /config:effective` 语义 | `body.channels` 按 Runtime 归属下发（rt-only 15 / rt-second 1） | ✅ |
| 错误码 | 仍走 `error.code`（`CHANNEL_BOT_CONFLICT/RUNTIME_NOT_FOUND/CHANNEL_RUNTIME_REQUIRED/CHANNEL_LIMIT_EXCEEDED/INVALID_URL`），OpenAPI 不枚举业务码 | ✅ 与日志 §5.2 一致 |

---

## 7. 新发现问题（分级）

### MINOR（2，未阻塞）

| ID | 问题 | 证据 | 影响/建议 |
|---|---|---|---|
| MINOR-09 | 通道上限与 bot_id 唯一性校验是 count-then-insert，非原子；并发创建可越过 16 或在两台 Runtime 登记同一 bot_id | 放大窗口探针：15→**27**、`validate_effective_config.valid=false`（`probe_channel_limit_race_amplified.log`）；自然 12 线程未复现 | 与 MAJOR-03/02 同类故障模式的并发残余；建议同事务（BEGIN IMMEDIATE）校验 + `bot_id` 唯一约束/IntegrityError→409 |
| MINOR-10 | 修复日志与 `wecom_protocol.py` 头部引用"官方 Python SDK wecom-aibot-sdk-python **0.1.7**"；实际官方仓库 `WecomTeam/wecom-aibot-python-sdk` 为 **1.0.1**（Node 1.0.6），且 wecom "15 个有效键"应为 13 有效 + 2 deprecated | `protocol_source.md` §1；`probe_r2.log` | 仅文档/注释准确性；协议结论不受影响。建议改引用与键数口径 |

### INFO（2，新增）

| ID | 说明 |
|---|---|
| INFO-05 | 订阅鉴权失败后 `run_forever` 按退避无限重试（≤30s/次）；官方 SDK 默认 5 次后放弃（`maxAuthFailureAttempts=5`）。建议设上限并把通道置终态，避免坏凭据长期刷网关 |
| INFO-06 | `connect()` 对"req_id 命中但缺 `errcode`"的 ack 视为成功（官方按 `errcode != 0` 判失败）。真实网关总会带 errcode，风险低；可改为缺省即失败以更严格 |

> 上轮 INFO-01..04 未在本轮范围内，保持原状。

---

## 8. 纪律与清理

- **只审查**：未改产品代码；4 处变异均还原，`git status` 最终仅 `docs/evidence/review_wecom_major_r2/` 与本报告。
- **未 push**：报告与证据本地 commit。
- **未用真实凭据**：仓库/证据无 `FA_WECOM_BOT_SECRET=` 值、无 `ww[0-9a-f]{16}`；只对官方网关做了 TLS 握手取证书，未发送订阅帧。
- **无容器残留**：本轮未启动容器/镜像。
- 临时文件：`/tmp` 下仅公开 SDK 源码与证书输出，无仓库外持久产物；探针脚本留在 `~/.hermes` scratch。

---

## 9. 结论

```
approved        = true
blocking_issues = 0
major_issues    = 0     （MAJOR-01/02/03 全部闭环）
minor_closed    = 8     （上轮 8 个 MINOR 全部核销）
minor_open      = 2     （MINOR-09 并发窗口 / MINOR-10 文档引用与键数口径）
info_open       = 2     （INFO-05 鉴权重试无上限 / INFO-06 缺 errcode 视为成功）
security_issues = 0     （未认证 401、响应无密钥、订阅凭据不进日志/快照）
```

**放行意见**：

1. 3 MAJOR 的修复可放行；企微长连接实现已与官方 SDK 同构并可被测试证伪，R2 真实机器人连线可以进行（部署后、真实凭据、由人类配合）。
2. MINOR-09 建议在多管理员/自动化并发创建通道前修复；单运维顺序操作不受影响。
3. MINOR-10 为文档/注释修正；INFO-05/06 可在下一轮健壮性批次处理。
