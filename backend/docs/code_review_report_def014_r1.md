# 代码审查报告：DEF-014 企微回包 40008 修复快审（R1）

- 审查人：backend_reviewer（独立复核，只审查不修改）
- 日期：2026-11-21
- 任务：kanban `t_6a1318fa`
- 审查对象：`backend/flash-agent-backend` @ `84c34ae`（含 `0042808` 核心修复 / `d654e97` 精修 / `be07a72` 收尾复验 / `84c34ae` SDK 复核记录）
- 缺陷证据：`docs/project_engineering_log.md` 15:05 条目 —— 人类入站私聊实测无响应，runtime 日志 `error=RESPOND_REJECTED: 回包 ack 失败 errcode=40008 errmsg=invalid message type` + 通道 disconnect
- 结论：**approved = true**（0 BLOCKER / 0 MAJOR / 2 MINOR / 5 INFO / security_issues = 0）

```
工作树状态：git status 干净，HEAD=84c34ae（审查期间未修改被测代码；
            所有变异验证在独立 git worktree 副本内完成，用后删除）
```

---

## 一、核销表（逐项独立验证，不采信自报）

| # | 审查重点 | 结论 | 关键证据（本报告附件 `docs/evidence/def014/reviewer_r1/`） |
| --- | --- | --- | --- |
| 1 | stream 回包帧与官方 SDK 逐字段核对 | ✅ 核销 | 见 §二（自行从 PyPI/npm 重新下载，sha256 与行号逐条比对） |
| 2 | mock 纠偏有效性（变异 → 测试红 → 还原绿） | ✅ 核销 | §三：变异 A（回 pack 改回 text）2 红、变异 B（mock 放过任意 msgtype）3 红、还原后 6 passed |
| 3 | 回包被拒不断连（ProtocolError / RespondError 只记数继续收发） | ✅ 核销（含 1 MINOR 测试缺口） | §四 + MINOR-01 |
| 4 | DEF-013 版本指针口径 / INFO-06 空回滚立即终态 | ✅ 核销 | §五：变异 D/E 各 1 红；口径与 `has_drift`/`in_sync` 一致 |
| 5 | 全量 pytest 复跑一次 | ✅ 592 tests / 0 failed / 1 skipped | §六（591 passed, 1 skipped, 407.48s，exit=0，junit 独立核对） |
| 6 | 新发现问题分级 | 0 BLOCKER / 0 MAJOR / 2 MINOR / 5 INFO | §七 |

---

## 二、stream 回包帧与官方 SDK 逐字段核对（自行下载，不采信自报）

### 2.1 独立取源与指纹

| 来源 | 取回方式 | sha256 | 备注 |
| --- | --- | --- | --- |
| `wecom-aibot-python-sdk==1.0.1` tarball | `files.pythonhosted.org/packages/source/w/wecom_aibot_python_sdk/wecom_aibot_python_sdk-1.0.1.tar.gz` | `c012d331b25b9471cc4f5c869bab9697ac66d3ef4083beeb6042da3de698d821` | **与仓库 `official_sdk_evidence.txt` 记录完全一致** |
| 同上 wheel（用于读源码，免解压依赖） | `pip download wecom-aibot-python-sdk==1.0.1 --no-deps` | `95e7c87b81dedc1962c0959df6359f01c4d46066de6775db5f4a9bd10e7e93fb` | METADATA：`Name: wecom-aibot-python-sdk` / `Version: 1.0.1` / `Author-email: WeCom <wecom@tencent.com>`（官方组织，非第三方移植包） |
| `@wecom/aibot-node-sdk@1.0.6` | `registry.npmjs.org` 元数据 → tarball | — | `dist/types/api.d.ts` 逐行核对 |

### 2.2 逐字段比对（回包 `aibot_respond_msg`）

| 协议字段 | 官方事实（出处） | 本仓库实现（出处） | 结论 |
| --- | --- | --- | --- |
| `cmd` | `WsCmd.RESPONSE = "aibot_respond_msg"`（`aibot/types.py`） | `CMD_RESPOND = "aibot_respond_msg"`（`wecom_protocol.py:64`），`respond_frame()`（`:158-161`） | ✅ |
| `headers.req_id` | 透传**原回调帧** `headers.req_id`（`client.py:125-127` `reply()`） | `wecom.py:581` 传 `callback.req_id`；`transports.respond()` → `respond_frame(req_id, body)`，空 req_id 抛 `CallbackError`（`wecom_protocol.py:159-160`） | ✅ |
| `body.msgtype` | 消息回包合法类型 = `stream` / `stream_with_template_card` / `template_card`（+ 媒体，`api.d.ts:394-418` 注释「主动发送 + 被动回复共用」） | `REPLY_MSG_TYPES`（`wecom_protocol.py:71-73`）**不含 text**；`reply_body_error()` 逐项校验（`:226-253`） | ✅ 一致 |
| `body.stream.id` | 首次回复设置的非空字符串（`client.py:149-150`；`api.d.ts:79-81`） | `generate_req_id("stream")` = `stream_<ms>_<hex8>`（`:139-146`, `:196`） | ✅ |
| `body.stream.finish` | bool（`client.py:151`；`api.d.ts:82-83` 可选） | `finish=True` 默认（每段结束帧，`:197`） | ✅（单帧 finish=true 用法见 INFO-01） |
| `body.stream.content` | 字符串，支持 Markdown，**≤ 20480 字节、必须 utf8**（`client.py:152`；`api.d.ts:84-85`） | `stream_body()` 强制 `str` 并按 utf-8 编码计长，超限抛 `REPLY_BODY_TOO_LARGE`（`:188-206`） | ✅ |
| `msgtype="text"` 的归属 | **只属于欢迎语** `aibot_respond_welcome_msg`（`client.py:171-186` `reply_welcome`；`api.d.ts:92-99` `WelcomeTextReplyBody`） | `text_body()` docstring 明确「欢迎语专用」；`WELCOME_MSG_TYPES = {text, template_card}`；`reply_body_error(text_body(...)) == "invalid_message_type:text"` | ✅ 口徑正确（接线情况见 INFO-02） |
| 主动发送 `aibot_send_msg` | 只有 `markdown` / `template_card` / 媒体，**无 text**（`client.py:286-302`；`api.d.ts:364-382` `SendMsgBody`） | `SEND_MSG_TYPES`（`:75`）+ `markdown_body()`（`:214-218`）；`manager.py:491` 主动发送已改 markdown | ✅ |
| `stream_with_template_card` | 需同时带 `stream` 与 `template_card`（`client.py:245-256`；`api.d.ts:115-119`） | `reply_body_error()` 对二者做结构校验（`:246-252`） | ✅ |

**核对结论**：修复方所依据的 `client.py:129-169 / :171-186 / :286-302` 行号与内容**与官方 1.0.1 源码逐字吻合**；`REPLY_MSG_TYPES` 含媒体类型也有 Node 1.0.6 `api.d.ts:394-418` 的显式注释支撑，不是臆加。40008 根因（把 text 回给 `aibot_msg_callback`）判定成立。

---

## 三、mock 纠偏有效性（亲跑变异，独立 worktree）

在 `84c34ae` 的独立 git worktree 内单点改回旧行为 → 跑用例 → 记录红 → 还原（`git diff` 空）→ 再跑绿。**主工作树全程未被改动。**

| 变异 | 改动 | 结果 | 日志 |
| --- | --- | --- | --- |
| A：回包类型改回 text（DEF-014 原缺陷） | `wecom.py::_respond` `stream_body(segment)` → `text_body(segment)` | **2 failed** / 4 passed：`test_manager_keeps_replying_with_official_stream`（mock 以 40008 拒收，等不到 replies）；`test_manager_stays_connected_after_rejected_reply`（该用例靠 monkeypatch `wecom_module.stream_body` 制造 40008，代码改用 `text_body` 后 patch 目标不存在 → 用例自身失败，同样报红） | `reviewer_r1/mutA_text_type.log` |
| B：mock 恢复「放过任意 msgtype」（镜像失真） | `mock_wecom.py` `body_error = reply_body_error(body)` → `None` | **3 failed** / 3 passed：`test_mock_rejects_text_reply_with_40008`、`test_mock_rejects_stream_reply_missing_finish`、`test_manager_stays_connected_after_rejected_reply` | `reviewer_r1/mutB_mock_accepts_text.log` |
| C：回包被拒即断链（旧行为） | `wecom.py::run_once` `if outcome == "link_down"` → `if outcome != "ok"` | **2 failed**：`test_respond_rejection_keeps_long_connection_alive`、`test_manager_stays_connected_after_rejected_reply` | `reviewer_r1/mutC_break_on_reject.log` |
| 还原后 | `git diff` 为空 | **6 passed** | 同目录（log 内 6 passed 行） |

**结论**：mock 纠偏**确实咬人**。变异 B 是关键证据 —— 旧 mock 镜像失真正是 DEF-014 漏网的根因，现在改回去立刻 3 红；而修复态（无变异）mock 以 `errcode=40008 invalid message type (invalid_message_type:text)` 拒收并记入 `rejected`，与现场真机日志同码同措辞。

---

## 四、回包被拒不断连（代码 + 用例核实）

代码路径（`runtime/channels/wecom.py`）：

- `_respond()` 三态：`ok` / `rejected` / `link_down`（`:596-629`）；
  - `stream_body()` 本地构造非法（`ProtocolError`）→ `_record_respond_failure()` + `rejected`（`:613-619`，`d654e97` 补）；
  - `transport.respond()` 抛 `RespondError`（网关 40008/40003、ack 超时，`transports.py:291-296`）→ 记数 + `rejected`（`:622-625`）；
  - 其它异常（连接已关等）→ `link_down`（`:626-628`）。
- `run_once()` 仅 `outcome == "link_down"` 才 `break` 重连（`:581-583`），`rejected` 后继续 `recv → handle → respond`。
- `_record_respond_failure()` 只写 `respond_failures` / `last_respond_error` / warning（`:631-639`），**不碰** `record.status`；`manager._effective_status()` 连接存活时强制 `connected` 并清 `record.last_error`（`manager.py:333-343`），snapshot 暴露 `respond_failures`/`last_respond_error`（`:365-368`）。

用例核实：

- 假传输单测：`test_respond_rejection_keeps_long_connection_alive`（`max_frames=2` 断言第二条仍被处理、`respond_failures==1`、只发出 1 帧成功回包）；
- **真实传输 + 真实 mock 的 manager 级**：`test_manager_stays_connected_after_rejected_reply`（monkeypatch `stream_body→text_body` 制造 40008；断言 `connected is True`、`status == "connected"`、`reconnects == 0`、第二条消息仍被处理、两次 `rejected` 均记录）；
- 修复态对照组：`test_manager_keeps_replying_with_official_stream`（`respond_failures==0`、`reconnects==0`、msgtype 全 stream）。

经变异 C 验证这两条用例确实咬住「不得 break」。**该重点项核销**；唯一的缺口是本地 `ProtocolError` 分支无用例（见 MINOR-01，不阻塞）。

---

## 五、DEF-013 / INFO-06 核实

### 5.1 DEF-013（`console/api/routes/fleet.py:149-176`）

- 旧口径：`runtime.effective_config_sha256`（设备**有效配置**哈希：三级继承合并 + channels 运行态）比 `desired.body_sha256`（**版本 body 快照**哈希）→ 只要有通道就恒 `pending`；
- 新口径：`config_status = "applied"` 以**版本指针** `applied_version_id == desired.id` 为锚，与 `reconcile_view.has_drift` / `effective_config_detail.in_sync` 同源；内容级漂移仍由 drift 扫描单列（避免列表里逐台重算三级合并的 N+1）。
- 口径判定**自洽**：`desired is None → unmanaged`、指针一致 → `applied`、`apply_status == "failed"` → `failed`、其余 `pending`，互斥且不重复判定。
- 用例：`tests/test_def013_fleet_config_status.py`（3 例，含「channels 存在 → applied」与「换版未应用 → pending」）；`d654e97` 的 `ensure_company_default()` 先落定公司默认模板再断言，去掉了与后台懒创建竞争的 flake（本审查连续复跑 3 次，每次 3 passed，无 flake：`reviewer_r1/def013_repeat3.log`）。
- **变异 D**（恢复 `effective_config_sha256 == desired.body_sha256`）→ `test_config_status_applied_with_channels` 1 红（`reviewer_r1/mutD_mutE_def013_info06.log`）。**核销。**

### 5.2 INFO-06（`console/api/routes/config_m2.py:243-259`）

- 空回滚判定：`applied_version_id == target and desired_version_id == target` → 直接 `transition(..., "succeeded", phase="applied", message="回滚目标与当前已应用版本一致，无需重新下发")`，不再等 Runtime 上报 `CONFIG_APPLIED`（旧实现靠 2×TTL=120s 补偿扫描收敛，`in_flight_tasks` 假性挂 2 分钟卡重启门禁）；非空回滚仍走 `accepted/config_pending`。
- 用例：`test_info06_noop_rollback.py` 正反两例（空操作 → 202 + `succeeded` + `finished_at` + `in_flight_tasks==0`；真回滚 → 仍 `accepted/running` + `in_flight_tasks==1` + `desired_version_id` 已切目标）。**反向用例存在**，不会把「真回滚」误判为秒成功。
- **变异 E**（`already_applied = False and (...)`）→ `test_noop_rollback_reaches_terminal_state_immediately` 1 红。**核销。**

---

## 六、全量回归复跑（独立）

```
cd backend/flash-agent-backend
.venv/bin/pytest -p no:cacheprovider --junitxml=<reviewer>/junit_full.xml > <reviewer>/full_pytest_reviewer.log
→ 591 passed, 1 skipped, 1 warning in 407.48s   (exit=0)
```

- junit 独立核对（不看控制台摘要）：`tests="592" failures="0" errors="0" skipped="1"`；
- 与修复方自报的 `591 passed, 1 skipped`（`docs/evidence/def014/full_pytest.log`，383.75s）**逐字一致**，无「少跑/漏跑」；
- 唯一的 skipped 为仓库既有标记跳过项，非本期跳过；
- 定向复跑（`test_def014_wecom_reply_protocol.py` + `test_wecom_protocol.py` + `test_wecom_channel.py` + `test_wecom_runtime_wiring.py` + `test_def013…` + `test_info06…`）**66 passed**（`reviewer_r1/targeted_wecom_def013_info06.log`）。

---

## 七、新发现问题分级

### BLOCKER（0）

无。

### MAJOR（0）

无。

### MINOR（2，不阻塞发布）

**MINOR-01｜`_respond` 的本地 `ProtocolError` 分支无用例覆盖（测试缺口）**
- 位置：`runtime/channels/wecom.py:613-619`（`d654e97` 新增分支）
- 问题：全仓无任何用例让 `stream_body()` 在连接循环里抛 `ProtocolError`（`grep REPLY_BODY` 无命中；`tests/test_wecom_protocol.py:97` 只验证协议层抛错本身），因此「本地构造非法 → 记数 + 不断链」这条行为**没有回归保护**。
- 影响：纯回归防护缺口，非功能缺陷。该分支实际几乎不可达（`shared/protocols/channel_schema.py:158` 把 `max_segment_chars` 限制在 100~4096 字符，最坏 4096×4=16384 字节 < 20480），属防御性代码。
- 建议：仿 `test_respond_rejection_keeps_long_connection_alive` 加一例 —— 把 `channel` 的 `max_segment_chars` 设为 > STREAM_CONTENT_MAX_BYTES 或 monkeypatch `stream_body` 抛 `ProtocolError(code="REPLY_BODY_TOO_LARGE")`，断言 `respond_failures==1` 且第二条回调仍被处理。

**MINOR-02｜主动发送失败原因不可观测、且不计入 `respond_failures`（口径不一致）**
- 位置：`runtime/channels/manager.py:507-521`（`_send_over_connection`）
- 问题：回包路径已把 40008/40003 的 `errcode/errmsg` 落到 `last_respond_error` 并计数；但主动发送（`aibot_send_msg`）失败时只返回 `{"status":"failed","error_code":"CHANNEL_SEND_FAILED","error":"RespondError"}` —— **只留异常类名，丢弃 errcode/errmsg**，也不累加任何计数器。
- 影响：运维/测试侧若主动发送被网关拒收（例如 markdown 内容超限、chatid 失效），`/v1/channels` 与 `/ready` 里看不到原因，只能翻日志；与 DEF-014 刚建立的「回包失败可观测」口径不一致。
- 建议：`_send_over_connection` 对 `RespondError`/`ProtocolError` 取 `getattr(exc,"code")` + 截断 `str(exc)`，写入 `error_code` / `error` 并可复用 `_record_respond_failure`（或单独 `send_failures`/`last_send_error`）；不要把链接层 `Exception` 与该分支混在一起吞掉。

### INFO（5，记录在案，无需本期处理）

- **INFO-01｜单帧 `stream`（新 id + `finish=true`）与官方示例的「两帧刷新」写法不同**：官方 `examples/basic.py:120,124` 是先 `finish=False` 再 `finish=True` 刷新同一 id；本实现每段直接一发 `finish=true`（协议类型允许，`api.d.ts:82` 的 `finish?` 可选）。mock 按类型/结构校验，无法证伪真机对「首帧即结束」的接受度 → **必须由人类入站复测（私聊发消息 → 应收到一条回复）最终确认**，本报告不能替代该验证。
- **INFO-02｜欢迎语链路只有协议口径、未接线**：`CMD_RESPOND_WELCOME` / `text_body()` 仅定义于 `wecom_protocol.py`，`WeComBotTransport` 无 `reply_welcome` 方法，`run_once` 对 `enter_chat` 类事件直接 `continue`（`wecom.py:569-575`）。即在口径正确的前提下，欢迎语目前发不出去；不属 DEF-014 范围。
- **INFO-03｜多段回复 = 同一 `req_id` 多次 `aibot_respond_msg`（不同 stream id）**：官方语义「不同 id 就是另一条消息」支持该做法，mock 接受，但真机是否允许对同一回调 req_id 连发多条、以及 5s ack 窗口是否够用，仍需真机复测覆盖（分段阈值 1200 字符默认，长回复才会触发）。
- **INFO-04｜`status="no_runner"` 与 runner 返回空串时用户零回包且不计数**：`wecom.py:408-421` 对 `no_runner` 只填 `reply` 不填 `segments`，runner 返回空时 `chunk_message("")` 也为空 → `_respond` 循环全部 `continue` → 既不回包也不计 `respond_failures`。用户侧表现为「无响应」，与 DEF-014 的现场症状同形但成因不同；属既有行为，建议后续单独定级（至少回一条「无法处理」的 stream）。
- **INFO-05｜`connection.last_error` 与 `last_respond_error` 双轨**：`_record_respond_failure()` 同时写 `connection.last_error`（`wecom.py:635`），而 `manager._run` 在循环结束时把 `connection.last_error` 落到 `record.last_error`（`manager.py:281`）。当前所有断链路径都会覆盖该字段（心跳超时 `:559`、连接错误 `:563`、link_down `:627`），因此不会误显示；但语义上「回复失败」混进了「链路错误」字段，后续可考虑只保留 `last_respond_error`。

### 安全审查（security_issues = 0）

- 四个提交 `git show | grep -iE "secret|password|token|bot_id\s*=\s*\""` 无任何凭据/密钥/真实 bot_id 落库；mock 仅用 `dev-secret`（测试夹具，且 Mock 默认开放模式）；
- `build/` 无新增外部网络调用；未关闭 TLS 校验；回包内容由服务端构造，无 eval/exec/不安全反序列化；错误信息只在日志/状态中保留 `errcode/errmsg` 前缀 + 160 字符截断，无凭据泄漏；
- 新增 `reply_body_error`/`send_body_error` 属**协议白名单校验**（正面收敛，降低向网关发送非法体的风险）。

---

## 八、正面观察

1. **协议事实单一落点**：`wecom_protocol.py` 成为唯一协议事实源，mock 与用例共用 `reply_body_error()`/`send_body_error()`，从结构上消除了「client 一套、mock 另一套」的镜像失真（DEF-014 的漏网根因）。
2. **错误分级到位**：`ok/rejected/link_down` 三态把「这条回复失败」与「链路失败」分开，是 40008 从「断连 P1」降级为「可观测计数」的关键设计。
3. **变异证据链完整**：修复方 6 处变异 + 本次独立 5 处变异结论一致（含 1 处逐条对比），用例确实咬人而非「摆设」。
4. 全量回归 592 例 0 失败，且与自报数字完全对得上。

---

## 九、最终结论

**Approve —— 放行部署后真机入站复测。**

- 40008 根因（回包 msgtype 用 text）已按官方 1.0.1 SDK 修正为 `stream`，逐字段与官方源码核对一致；
- 「回包被拒 → 断连」已改为「只计数不断链」，且由真实传输 + mock 的 manager 级用例守住；
- mock 失真已纠正，改回旧行为会立刻红；
- DEF-013 / INFO-06 口径修正均有正反用例 + 变异证据；
- 0 BLOCKER / 0 MAJOR，2 MINOR（1 处测试缺口、1 处主动发送可观测性）与 5 INFO 建议并入后续清账批，不阻塞本次发布。

**发布后必须由人类完成的验证（不可由 mock 替代）**：企微私聊发一条消息 → 应收到一条 stream 回复且 `channels` 状态 `connected`、`respond_failures=0`、`reconnects` 不增长（INFO-01/03 的真机确认点）。
