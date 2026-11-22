# 修复日志：BUG-R4-002 写审批「拒绝」后无回执

- 日期：2026-11-22
- 任务卡：`t_d33347f2`（R4 真实用户旅程 J2 / WC-006）
- 缺陷来源：`docs/test_report_r4.md` §J2-11、`docs/evidence/test_r4/api/j2_wecom_gateway_transcript.json`
- 结论：**已修复**，拒绝与批准两条链路对称（同投递机制、同分段规则），幂等，批准路径无回归。

## 1. 缺陷与根因

R4 J2-11：Console 点「拒绝」后审批状态正确变为 `rejected`，但**企微侧收不到任何回包**——
网关侧 `replies` 只有 2 条 ack + 2 条待审批提示，`outbound` 只有批准执行的那 1 条。

代码定位（两处都缺，缺任一处用户都收不到说明）：

1. `runtime/channels/wecom.py::WeComChannel.approve()`
   ```python
   item = self.approvals.decide(approval_id, approved=False, decided_by=decided_by)
   return {"status": "rejected", "approval_id": approval_id, "item": approval_payload(item)}
   ```
   直接返回，**不产生** `reply`/`segments`；批准分支则会产出 `reply` + `segments`。
2. `runtime/channels/manager.py::ChannelManager.approve()`
   ```python
   if status in {"executed", "failed"}:   # 拒绝不在投递集合里
       delivered = await self.send(...)
   ```
   即使通道侧给了文案也不会投递。Console `POST /channels/{id}/approve` 只把 Runtime
   的 `delivery` 原样透传并写审计，本身不做补发——所以修复点必须在 Runtime。

## 2. 修复

### `runtime/channels/wecom.py`

- 新增 `REJECTION_TASK_SUMMARY_CHARS = 300` 与 `rejection_notice(item)`：生成拒绝回执
  文案（「审批已拒绝」+ 任务摘要 + 审批人 + 审批单号；摘要超长截断）。
- `approve(approved=False)` 分支在 `decide()` 之后产出 `reply` 与 `segments`
  （`chunk_message(..., max_chars=self.config.max_segment_chars)`），与批准分支同源规则。
- `already_decided`（重放/已决策）分支**不变**：不生成回执，因此不会重复打扰。

回执样例：

```
审批已拒绝：本次写操作未执行，未产生任何业务变更。
任务摘要：请删除测试记录 B：R4-J2 审批旅程 B
审批人：qa_tester
审批单号：d3d936cf-550a-49db-acee-f7d01630cc48
```

### `runtime/channels/manager.py`

- 投递集合由 `{"executed", "failed"}` 扩为 `{"executed", "failed", "rejected"}`：拒绝
  回执与批准回执走同一个 `send()`（同一目标解析：`chat_type`/`chat_id`/`user_id` 取自
  审批项；同一 `max_segment_chars` 分段；HTTP 网关与长连接 `aibot_send_msg` 两种形态
  自动适配），投递结果放进 `result["delivery"]`，Console 原样透传给前端。
- `already_decided` / `in_progress` 仍不投递（幂等：重放不发第二次）。

### 不改动的东西

- **契约无变化**：`ChannelApproveOut` 已有 `delivery` 字段，`rejected` 的 `message`
  文案保持不变（前端 `tests/channelApprovals.test.ts` 逐字断言）。重新导出 OpenAPI
  （`scripts/export_openapi.py`，83 paths）后 `git diff` 为空，故契约文件无 diff。
- Console 路由/审计逻辑无需改（`delivery` 已透传；审计此前就记录 `status=rejected`）。

## 3. 回归测试

新增 `tests/test_bug_r4_002_rejection_receipt.py`（7 条）+ `tests/test_wecom_runtime_wiring.py`
新增 1 条真实长连接用例 `test_rejection_delivers_receipt_over_long_connection`：

| 用例 | 断言 |
|---|---|
| `test_rejection_returns_receipt_with_task_summary` | `rejected` 携带「审批已拒绝」+ 任务摘要 + 审批人 + 审批单号；`segments == chunk_message(reply, 120)` |
| `test_rejection_receipt_uses_same_segmentation_rule` | 长任务 + `max_segment_chars=100` → 多段、每段 ≤100、拼接等于全文、摘要被截断 |
| `test_repeated_rejection_does_not_resend` | 第二次拒绝 `already_decided` 且**无** `reply`/`segments` |
| `test_approved_path_receipt_is_unchanged` | 批准仍是 runner 执行结果回执，不含拒绝文案 |
| `test_rejection_notice_is_plain_and_bounded` | 800 字任务 → 回执 <500 字（摘要截断） |
| `test_manager_delivers_rejection_and_is_idempotent` | 拒绝真的 POST 到出站网关（`delivery.ok=true`、`mode=http`）、业务写未执行；重复拒绝不重复投递；批准仍投递执行结果 |
| `test_manager_rejection_receipt_covers_all_segments` | `max_segment_chars=60` → 拒绝回执逐段投递，`segment_index` 连续、每段 ≤60 |
| `test_rejection_delivers_receipt_over_long_connection` | 真实 Mock 企微长连接：拒绝后 `aibot_send_msg`（markdown）出现拒绝说明、`chatid` 正确、`state["rejected"]` 为空；重复拒绝不重发 |

变异验证（两处分别回退，确认用例是真红）：

- 去掉 manager 的 `"rejected"` 投递 → `3 failed, 5 passed`；
- 还原 `approve(approved=False)` 的裸 `return` → `6 failed, 2 passed`；
- 恢复修复 → 全绿。

全量 pytest（终态树亲跑一次，`-o addopts=""`，输出重定向只读 tail）：

```
659 passed, 1 skipped, 1 warning in 210.61s (0:03:30)   exit 0
```

（改前基线 651 passed / 1 skipped，新增 8 条 → 659；`junitxml` 计数一致：
`tests=660 failures=0 errors=0 skipped=1`。修复树首跑 659 passed / 217.52s，
补齐 approve 端点契约说明并重导出 OpenAPI 后终态树再跑仍为 659 passed。）

## 4. 真实链路探针（改前 / 改后）

`docs/evidence/bug_r4_002/probe_reject_receipt.py`：真实 Runtime app（`create_runtime_app`）
+ 真实 Mock 企微 WebSocket 网关 + 真实 Mock LLM（同 R4 J2 链路，全部进程内，无外部依赖）。

- 改前（`probe_before_fix.log`，临时回退 manager 投递集合）：
  `AssertionError: BUG-R4-002：拒绝后没有任何投递（delivery=None，outbound 0→0）`
- 改后（`probe_after_fix.log` / `probe_after_fix.json`）：

```
reject:          status=rejected, delivery={ok:true, mode:ws, sent:1}
                 outbound 0→1，文本含「审批已拒绝」+「请删除测试记录 B：R4-J2 审批旅程 B」
reject_replay:   already_decided，outbound 1→1（不重发）
approve:         executed, delivery={ok:true, sent:1}，outbound 追加「这是 Mock LLM 的回答…」
gateway:         replies_total=4（2 ack + 2 待审批），outbound_total=2（改前 1）
verdict:         PASS
```

`replies_total=4` 与 R4 报告一致；`outbound_total` 由 1 → 2，多出的正是拒绝回执。

## 5. 范围核查（其他通道类型）

- `ChannelManager.apply_config()` 只接入 `channel_type == "wecom"` 的通道（其余类型显式
  跳过），当前代码库不存在第二种通道适配器；投递逻辑在 manager 层、与通道类型无关，
  未来新增通道只要 `approve()` 返回 `reply`/`segments` 即自动获得对称投递。
- Console 侧无同构问题：`/channels/{id}/approve` 只做权限/CSRF/审计 + 透传 Runtime 的
  `delivery`，不在 Console 造消息。
- 前端 dev mock（`frontend/.../src/mocks/handlers/resources.ts`）里 approve 的
  `delivery` 仍只在批准分支赋值，与后端新行为有偏差；该 mock 仅用于前端离线开发，
  不参与 R4 真实链路，本次未改（不属本卡后端范围）。

## 6. 变更清单

| 文件 | 变更 |
|---|---|
| `runtime/channels/wecom.py` | `rejection_notice()` + 拒绝分支产出 `reply`/`segments` |
| `runtime/channels/manager.py` | 投递集合加入 `rejected`（同一 `send()`） |
| `tests/test_bug_r4_002_rejection_receipt.py` | 新增 7 条回归用例 |
| `tests/test_wecom_runtime_wiring.py` | 新增 1 条真实长连接拒绝回执用例 |
| `docs/evidence/bug_r4_002/*` | 探针脚本 + 改前/改后证据 |
| `docs/fix_log_backend_bug_r4_002_20261122.md` | 本日志 |
