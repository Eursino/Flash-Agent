# 修复日志：DEF-014（P1）企微回包 40008 + DEF-013（P2）+ INFO-06（P3）

- 日期：2026-11-21
- 任务：kanban `t_9ea6bc6e`
- 仓库：`backend/flash-agent-backend`（本地提交，未 push）
- 现场证据：测试服务器 runtime 日志
  `channel qa-test-wecom disconnected error=RESPOND_REJECTED: 回包 ack 失败 errcode=40008 errmsg=invalid message type`

---

## 一、DEF-014（P1）：回包类型非法被企微 40008 拒收，且拒收导致整条长连接断开

### 1.1 官方协议依据（以官方 SDK 源码为准，不猜）

采集原文见 `docs/evidence/def014/official_sdk_evidence.txt`（含行号与 tarball 出处）。

| 事实 | 出处 |
| --- | --- |
| `aibot_respond_msg` 是消息回包命令 | `wecom-aibot-python-sdk==1.0.1` `aibot/types.py:75-76`（`WsCmd.RESPONSE`）；`@wecom/aibot-node-sdk@1.0.6` `dist/types/api.d.ts:36` |
| **消息回调的正式回复是 `msgtype="stream"`**（`stream:{id,finish,content}`，content 支持 Markdown，≤20480 字节） | Python SDK `aibot/client.py:129-169`（`reply_stream`）；Node `dist/types/api.d.ts:76-91`（`StreamReplyBody`）；官方示例 `examples/basic.py` 的 `on_text_message` 就是用 `reply_stream` 回文本 |
| **`msgtype="text"` 只属于欢迎语**（`aibot_respond_welcome_msg`），不能用于消息回包 | Python SDK `client.py:171-186`（`reply_welcome`）；Node `dist/types/api.d.ts:92-99`（`WelcomeTextReplyBody`）+ `:105-106`（`WelcomeReplyBody` 联合类型） |
| 回包还允许 `template_card` / `stream_with_template_card` | `client.py:188-258`；`api.d.ts:107-119` |
| 媒体（`file/image/voice/video`）主动发送与被动回复共用 | `api.d.ts:394-418`（`SendMediaMsgBody`，注释明写「主动发送 + 被动回复共用」） |
| **主动发送 `aibot_send_msg` 只允许 `markdown` / `template_card` / 媒体，同样没有 text** | `client.py:286-302`；`client.py:292-297` 文档串「支持 markdown 或 template_card 格式」；`api.d.ts:364-382`（`SendMsgBody`） |

结论：旧实现把 `{"msgtype":"text","text":{"content":...}}` 回给 `aibot_msg_callback`，
网关判定「消息类型非法」→ `errcode=40008`。这与现场日志完全吻合。

### 1.2 修复内容

1. **`runtime/channels/wecom_protocol.py`**
   - 新增协议常量：`REPLY_MSG_TYPES`（回包允许类型，**不含 text**）、`SEND_MSG_TYPES`
     （主动发送允许类型，不含 text）、`WELCOME_MSG_TYPES`、`STREAM_CONTENT_MAX_BYTES=20480`、
     `ERRCODE_INVALID_MESSAGE_TYPE=40008`；
   - 新增 `stream_body(content, stream_id=..., finish=True)`：官方流式回包体
     （自动生成 `stream_<ms>_<rand>`，单帧超 20480 字节 → `REPLY_BODY_TOO_LARGE`）；
   - 新增 `markdown_body(content)`：主动发送体；
   - `text_body()` 明确标注**仅欢迎语**使用（保留给 `aibot_respond_welcome_msg`）；
   - 新增 `reply_body_error()` / `send_body_error()`：协议层的类型/结构校验（Mock 与用例共用
     同一份「官方协议事实」，避免再出现 client 与 mock 各自一套口径）。
   - 模块 docstring 补全回包/主动发送的类型约束与逐条出处。

2. **`runtime/channels/wecom.py`**
   - `WeComLongConnection._respond` 回包体由 `text_body` 改为 `stream_body`（分段=多条
     stream 消息，每段 `finish=true`，顺序即消息顺序）；
   - **回包被拒不再断开长连接**：`_respond` 返回三态 `ok / rejected / link_down`；
     `rejected`（`RespondError`：网关拒收 40008、ack 超时等）只记录 + 计数
     （`respond_failures`、`last_respond_error`）并继续收发；只有 `link_down`
     （发送通道本身故障，非 ack 层）才结束本轮重连。旧实现 `return False → break`，
     这正是现场「人类发一条消息 → channel disconnected」的直接原因。

3. **`runtime/channels/manager.py`**
   - 主动发送（长连接形态）由 `text_body` 改为 `markdown_body`（`aibot_send_msg` 也不接受 text）；
   - `snapshot()` 增加 `respond_failures` / `last_respond_error`（`/v1/channels`、`/ready`、
     `CHANNEL_COMMAND status` 共用），回包失败可观测但不再影响连接状态。

4. **`mocks/mock_wecom.py`（镜像失真修复）**
   - `aibot_respond_msg` 走 `reply_body_error()`：`msgtype` 不在官方允许集合（如 `text`）
     → **`errcode=40008 invalid message type`** 并记入 `rejected`（`invalid_message_type:text`）；
     `stream` 缺 `id/finish/content` 同样 40008；旧 Mock 接受任意 msgtype，才让缺陷漏网；
   - `aibot_send_msg` 走 `send_body_error()`：`text` 等非法类型 → 40008；
   - 回复文本从 `stream.content` / `markdown.content` 提取（`replies[].text` 语义不变）。

### 1.3 用例与变异验证

新增 `tests/test_def014_wecom_reply_protocol.py`（6 例）：
官方 stream 回包被接受；`text` 回包被 Mock 以 **40008** 拒绝；`stream` 缺 `finish` 被拒；
回包被拒后长连接保持（第二条消息照常处理、`respond_failures=1`、不再退出循环）；
manager 级「回包被拒仍 `connected`、`reconnects=0`、后续消息照常处理」；
修复态下两条消息都拿到 stream 回包且 `rejected == []`。

变异验证（详见 `docs/evidence/def014/mutations.md`）：
- 变异 1（回包换回 text）→ 5 个用例红；
- 变异 2（回包被拒即 break）→ 2 个用例红；
- 变异 3（Mock 放过任意 msgtype）→ 3 个用例红。

---

## 二、DEF-013（P2）：存在 channels 时 `config_status` 恒 `pending`

### 根因（口径不一致）

`console/api/routes/fleet.py` 用
`runtime.effective_config_sha256 == desired.body_sha256` 判定「已应用」：

- 左边是设备上报的**有效配置**哈希（三级继承合并 + `channels` 运行态资源；控制面
  `_handle_config_applied` 校验的也是 `body_sha256(effective_config(db, runtime_id))`）；
- 右边是 `ConfigVersion.body_sha256`，即**版本 body 快照**哈希（不含 channels）。

只要 Runtime 名下有通道，两者永不相等 → 恒 `pending`；而同口径的
`reconcile_view.has_drift` / `drift` 扫描（`applied_hash_mismatch`、
`effective_changed_since_apply`）与 `effective_config_detail.in_sync` 都判「已同步」，
面板与对账结论互相矛盾。

### 修复

`config_status` 以**版本指针**为锚：`applied_version_id == desired_version_id` → `applied`；
无 desired → `unmanaged`；期望版本 `apply_status=failed` 且未应用 → `failed`；其余 `pending`。
与 `has_drift` / `in_sync` 的指针判定同一口径。内容级一致性（哈希不符=内容漂移）仍由
drift 扫描单列 —— 它是「内容是否与你以为的一致」，与「这个版本应用了没有」是两个问题；
在列表里逐台重算三级合并（含 channels）会回到 N+1（N-08 已修的性能坑），故不在列表状态里重复判定。
响应字段 `effective_config_sha256` 保持不变，需要内容比对时用 `/drift` 或该字段。

用例：`tests/test_def013_fleet_config_status.py`（3 例）
- channels 存在、有效配置哈希 ≠ 版本 body 哈希（断言两者确实不同）→ `config_status=applied`，
  且同一时刻 `has_drift=false` / `in_sync=true`（口径一致）；
- 期望换版但未应用 → `pending`（口径统一没错杀「真未应用」）；
- 无期望版本 → `unmanaged`。
变异 4（恢复旧 sha 比较）→ 用例红。

---

## 三、INFO-06（P3）：回滚空操作 120s 才终态 —— 快修

`console/api/routes/config_m2.py`：回滚目标 = 当前 `applied` 且 = `desired` 时属**空操作**，
Runtime 不会上报 `CONFIG_APPLIED`，旧实现只能靠 `control_command_ttl_seconds×2 = 120s`
补偿扫描收敛。现在直接给终态 `succeeded/applied` + `finished_at`，`in_flight_tasks` 立即归零；
非空回滚仍保持 `accepted/config_pending` 等设备回报（未被快修误判）。

用例：`tests/test_info06_noop_rollback.py`（2 例：空操作立即终态 + 真实回滚仍等待回报）。
变异 5（恢复无条件 accepted）→ 用例红。

---

## 四、回归

- 全量：`591 passed, 1 skipped`（`docs/evidence/def014/full_pytest.log`，
  `.venv/bin/python -m pytest -o addopts="" -q --junitxml=...` 重定向后读摘要；
  junit 口径 `tests=592 failures=0 errors=0 skipped=1`，执行 383.75s，`pytest_exit=0`）。
- 收尾补充（commit `d654e97`）：回包体**本地构造**即非法（`ProtocolError`，如单帧超 20480
  字节）也按「这一条回复失败」处理（记 `respond_failures`），不再冒泡成链路异常；
  DEF-013 用例先落定「公司默认」模板再断言，消除后台懒创建与用例写入的竞争 flake。
- 收尾会话复验变异 6（Mock 恢复放过任意 msgtype）→ 3 红、还原后 6 passed，
  日志 `docs/evidence/def014/mutation6_fresh_mock_validation.log`。
- 改动文件：`runtime/channels/{wecom_protocol,wecom,manager}.py`、`mocks/mock_wecom.py`、
  `console/api/routes/{fleet,config_m2}.py`、3 个受影响用例文件 + 3 个新增用例文件。

## 五、部署后的真实连线复核（交人类，不在本任务内做）

修复后由人类部署到测试服务器，在企微私聊机器人发一条消息，确认：
① 机器人正常回消息（`msgtype=stream`）；② runtime 日志无 `RESPOND_REJECTED`；
③ `GET /v1/channels` 里 `status=connected`、`reconnects=0`、`respond_failures=0`。
