# v1.3.1 F3 P1 工程日志：企微原生审批卡片（后端）

- 任务卡：`t_746b6584`
- 分支/worktree：`v1.3.1/f3-card` @ `.worktrees/t_746b6584`，基线 `6f27363`
- 提交：`116aa14`（实现 + 23 用例 + 契约 + 部署文档），随后证据/日志提交
- 证据：`docs/evidence/v131_f3_card/README.md`

## 1. 为什么这样做（关键决策）

1. **决策仍在 Runtime 内、与 P0 共用同一入口**。设计稿 §4.1 设想「Runtime → Console 设备凭据
   统一决策端点」，但 v1.1.1 FIX-F3P0 已把文本审批落在 `WeComChannel.approve()`（decide → claim →
   凭据重放）。P1 若另开 Console 通路，就会出现两套状态机/两处审计。P1 因此把卡片事件也送进
   `_handle_approval_command(..., source="wecom_card")`：授权名单、TTL、终态幂等、执行与凭据
   完全同源，只多一个 `decided_via=wecom_card` 的来源标记。Console RBAC/四眼仍需独立卡（需 Console DB）。
   **Runtime 侧四眼**（`require_four_eyes`，发起人不可自批）由 `t_a034411f`（v1.3.1/f3-card-fix）
   落实，见 `docs/fix_log_backend_v131_f3_card_fix_20261130.md`；本句原意仅指 Console 侧 RBAC 四眼。
2. **待处理事件不落 PG、不开迁移 0019**。Runtime 进程没有 Console DB 连接（PG 只在 Console），
   审批项本身也落在 Runtime 本地 JSON。强行加 0019 会引入「Runtime 直连 Console DB」的新安全面。
   实现用与 `ApprovalStore` 同口径的原子 JSON 台账 `wecom_card_events.json`：`msgid` 唯一键、
   fsync+rename 落盘，写事件发生在**任何校验/决策之前**；决策失败保留 `status=pending` + error，
   「无自动重投、失败不丢」。
3. **5 秒窗口与「批准要执行工具」冲突的解法**。审批执行可能远超 5 秒，而 `aibot_respond_update_msg`
   一个 `req_id` 只能回一次。实现：3.5 秒预算内决策完成 → 回帧直接是最终状态卡；超时 → 立刻回
   「处理中」保住窗口，决策完成后用 `aibot_send_msg` 补发最终状态卡。两条路径都有用例。
4. **多审批人 task_id 唯一**。真机：同 bot `task_id` 不可重复。单审批人 `task_id=approval_id`
   （字面要求）；第 2 人起 `<approval_id>-<n>`，映射落审批项 `card_tasks`，事件按台账反查
   （不解析字符串，避免伪造事件猜到派生 id）。
5. **卡片内容脱敏**。只展示任务摘要（用户自己发的原文，≤200 字）、风险级、工具名、
   参数 `sha256[:8]`、有效期；**绝不展示参数值/命令/令牌**（D13）。最终执行回执也不写进卡片。
6. **顺手修掉一个潜在断线缺陷**：`ChannelManager._settings_of()` 此前漏了 `approvers` /
   `approval_ttl_seconds`，`connect()` 在任务结束后重建通道时会把审批人名单清空（企微内突然没人
   能批）。本卡把 4 个审批/卡片键补进 round-trip，并有用例。

## 2. 改动面

| 文件 | 内容 |
|---|---|
| `runtime/channels/wecom_protocol.py` | `CMD_RESPOND_UPDATE` / `EVENT_TEMPLATE_CARD` / 卡片常量；`template_card_body`、`update_template_card_body`、`template_card_error`、`update_msg_body_error`、`CardAction`、`parse_card_action`（U1 嵌套字段纠偏） |
| `runtime/channels/wecom.py` | `WeComConfig.approval_card_enabled/business_write`；`build_approval_card`、`card_eligible`、`card_recipients`、`looks_like_encrypted_userid`、`CardEventStore`；`ApprovalStore.get_by_task_id/note_card/set_card_state/cards`；`WeComChannel.handle_card_action`；`WeComLongConnection._send_approval_cards/_handle_card_event/_finish_card_followup/_refresh_approval_cards/refresh_approval_card`；`_handle_approval_command(source=...)`；文本/Console 决策后同步卡片 |
| `runtime/channels/transports.py` | `respond_update()`（`aibot_respond_update_msg`，本地先按 `update_msg_body_error` 校验） |
| `runtime/channels/manager.py` | `_settings_of` 补审批/卡片键；`status` 增加 `card_attention` + `approval_card.{sent,send_failures,decisions,denied,refreshes,pending_events}`；Console `approve` 后刷新卡片 |
| `mocks/mock_wecom.py` | `/__mock/push_event`（镜像 U1 事件帧，支持 duplicate 同 msgid 重投）；`aibot_respond_update_msg` 校验（response_type/卡片结构/`task_id` 一致，否则 40058）与记账 `card_updates` |
| `shared/protocols/channel_schema.py` | 两个新设置键（boolean，默认 true/false） |
| `tests/test_v131_f3_card.py` | 23 例（构造/出站/决策/幂等/5s/先持久化/离线刷新/加密 userid/flag/Mock 端到端） |
| `tests/test_wecom_runtime_wiring.py` | 契约键集断言补两个新键；`MockWeComServer.push_event/card_updates_for` |
| `docs/deployment/05_runtime.md`、`07_config_secrets.md` | 协议面 §2.5；设置键与部署 checklist §4.5（明文 userid 前置条件） |
| `docs/contracts/openapi.json` | 重导（112 paths，md5 `40bd4a63…`） |

## 3. 门禁

- 变异 8/8 全红（出站/回调/幂等/5s/先持久化/离线刷新/加密 userid/flag 回退）。
- 定向回归 163 passed / 1 skipped / 0 failed；本卡 23 passed。
- 全量 PG 矩阵：**2528 passed / 8 skipped / 0 failed / 0 errors**（2536 收集，22:06；log `docs/evidence/v131_f3_card/pg_matrix.log`）。
- 契约双副本 md5 `40bd4a63f1bcee155199c01321a83589`（重导四份一致，112 paths）；凭据扫描 14 文件 0 命中。
- 未 push、未改 main；宿主机未起临时容器/长连接进程（Mock 全部是测试内 uvicorn 线程，已回收）。
