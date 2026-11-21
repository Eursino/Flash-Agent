# 协议事实溯源（MAJOR-01 复审证据）

- 目的：不采信修复方自报，独立核对 `WeComBotTransport` 的帧序列与**企业微信智能机器人长连接**真实协议。
- 时间：2026-11-21（UTC）
- 纪律：**未使用任何真实凭据、未登录官方网关、未建立业务连接**；只做了公开源码/文档与 TLS 证书身份核对。

## 1. 权威来源

| # | 来源 | 说明 | 获取方式 |
|---|---|---|---|
| S1 | `WecomTeam/wecom-aibot-python-sdk`（官方 Python SDK，`master`，`pyproject.toml` version **1.0.1**，作者 `wecom@tencent.com`） | 企业微信官方组织 `WecomTeam` 仓库，`aibot/ws.py` / `aibot/client.py` / `aibot/types.py` | `https://raw.githubusercontent.com/WecomTeam/wecom-aibot-python-sdk/master/aibot/ws.py` 等 |
| S2 | `WecomTeam/aibot-node-sdk`（官方 Node SDK，`@wecom/aibot-node-sdk` **1.0.6**） | 与 S1 同协议的 TypeScript 实现，`src/ws.ts` / `src/types/message.ts` | `https://codeload.github.com/WecomTeam/aibot-node-sdk/tar.gz/refs/heads/main` |
| S3 | 网关身份 | `openws.work.weixin.qq.com:443` TLS 证书：`subject=C=CN, ST=Guangdong Province, L=Shenzhen, O=Tencent Technology (Shenzhen) Company Limited, CN=work.weixin.qq.com`，issuer `DigiCert`（有效期 2026-10-09 ~ 2027-04-25） | `openssl s_client -connect openws.work.weixin.qq.com:443` |
| S4 | PyPI `wecom-aibot-sdk` 1.0.8 | 第三方 Python 移植（`xiaowangzhixiao/wecom-aibot-python-sdk`，README 自述是 `@wecom/aibot-node-sdk` 的 Python 版本），仅作旁证 | `https://pypi.org/pypi/wecom-aibot-sdk/json` |

> 修复日志写“依据官方 Python SDK `wecom-aibot-sdk-python` 0.1.7”。实测官方仓库为
> `WecomTeam/wecom-aibot-python-sdk`，`pyproject.toml` 版本 **1.0.1**（无 0.1.7 标签/发布）；
> 协议结论不变，但引用名称/版本不准确（见复审报告 MINOR-10）。

## 2. 逐项对照（官方源 → 本仓库实现）

| 协议事实 | 官方源证据 | 本仓库实现 | 结论 |
|---|---|---|---|
| 专用 ws 网关 `wss://openws.work.weixin.qq.com` | S1 `ws.py:24` `DEFAULT_WS_URL = "wss://openws.work.weixin.qq.com"`；S1 README:9,235；S2 `src/ws.ts:7` | `wecom_protocol.py:36` `DEFAULT_BOT_WS_URL`；`transports.py:102` 默认值 | ✅ 一致 |
| 订阅鉴权帧 `{"cmd":"aibot_subscribe","headers":{"req_id"},"body":{"bot_id","secret"}}` | S1 `ws.py:174-186`；S2 `src/ws.ts:204-221` | `wecom_protocol.py:110-115` `subscribe_frame()` | ✅ 字段/位置一致 |
| 订阅响应：**同一 req_id**、无 cmd、`errcode/errmsg` | S1 `ws.py:243-261`；S2 `src/ws.ts:273-305` | `transports.py:145-169` 按 req_id 等待 ack，`errcode!=0` 抛 `AuthenticationError` | ✅ 一致 |
| 心跳 `{"cmd":"ping","headers":{"req_id"}}`，同 req_id 回 `errcode=0` | S1 `types.py:72`、`ws.py:307-331`；S2 `src/ws.ts:342-366` | `wecom_protocol.py:118-122`；`transports.py:247-266` | ✅ 一致 |
| 连续丢失 pong 上限 = **2** | S1 `ws.py:89-90` `_max_missed_pong=2`；S2 `src/ws.ts:47` | `wecom_protocol.py:52` `MAX_MISSED_PONGS=2` | ✅ 一致 |
| 消息回调 `cmd="aibot_msg_callback"`，**消息体在 `body`** | S1 `ws.py:232-241`；S2 `src/ws.ts:227-239` | `wecom_protocol.py:191-206` `parse_callback()` 只认 `body` | ✅ 一致 |
| 回调字段：`msgid/aibotid/chatid/chattype/from.userid/create_time/msgtype/text.content/mixed.msg_item` | S1 `types.py`（`MessageType`/`BaseMessage`，与 S2 `src/types/message.ts:96-160` 同构） | `wecom.py:138-163` `inbound_from_callback()`；`wecom_protocol.py:209-250` `extract_text()` | ✅ 一致（群聊缺省 `chatid` 时回落 userid 仅单聊） |
| 事件回调 `cmd="aibot_event_callback"`，`body.event.eventtype`；`disconnected_event` = 同 bot 新连接把自己踢下线且**不应重连** | S2 `src/ws.ts:241-267`、`src/types/event.ts:25` | `wecom_protocol.py:176-184`；`transports.py:214-221`；`wecom.py:562-567` | ✅ 一致 |
| 回包 `{"cmd":"aibot_respond_msg","headers":{"req_id":"<原回调 req_id>"},"body":{...}}` | S1 `ws.py:383-401`；S2 `src/ws.ts:446-462` | `wecom_protocol.py:125-128`；`transports.py:269-271`；`wecom.py:586-601` 逐段沿用原 req_id | ✅ 一致（变异验证会被 mock 40003 捕获） |
| 主动发送 `{"cmd":"aibot_send_msg","headers":{"req_id"},"body":{"chatid",...}}` | S1 `client.py:286-302`；S2 `src/client.ts:440-455` | `wecom_protocol.py:131-138`；`transports.py:273-275` | ✅ 一致（`chatid` 单聊=userid、群聊=chatid） |
| 回包体必须 `msgtype` + 同名对象（如 `text.content`） | S2 `types/api.ts` / S1 `types.py`；S2 `src/ws.ts` 流式回复队列按 req_id | `wecom_protocol.py:141-143` `text_body()`；mock 拒绝缺 `msgtype`/非 dict `text` | ✅ 一致 |

## 3. 结论与边界

- **协议实现与官方 SDK（Python 1.0.1 / Node 1.0.6）一致**，覆盖订阅鉴权、req_id 关联、心跳丢 ack 判死、回调 body 嵌套、按原 req_id 回包、主动发送、被踢不重连。
- 网关 host 的 TLS 证书属于腾讯企业微信域名，非伪造域名。
- **未做真实凭据连线**（R2 部署后由人类配合执行）；本证据链能证明“实现与官方 SDK 同构”，不能替代真实网关端到端。
- 协议级 mock（`mocks/mock_wecom.py`）按同一事实校验（缺 `headers.req_id` → 40003、未知 req_id → 40003、订阅缺凭据 → 40001、回包缺 `msgtype` → 40000、同 bot 互踢），并通过 4 处变异验证证明可证伪（见复审报告 §3）。
