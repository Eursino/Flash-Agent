# 后端代码审查报告：BUG-R4-002（写审批「拒绝」后无回执）修复快审 R1

- **审查任务**：`t_65253a7e`（backend_reviewer）
- **审查时间**：2026-11-22 16:03–16:25 UTC
- **审查对象**：`backend/flash-agent-backend` HEAD `42265df`（工作区干净，**未 push**），基线 `bc05bc0` 之后 4 commit：
  - `f217f1f` fix(BUG-R4-002)：拒绝回执与批准对称投递（`wecom.rejection_notice()` + `manager.approve()` 投递集合加 `rejected`）
  - `26234bb` docs：修复日志 + 改前/改后真实链路探针证据
  - `7f62b3f` docs：approve 端点契约说明补充（重导出 OpenAPI）
  - `42265df` docs：修复日志终态 pytest 数字
- **缺陷口径**：R4 J2-11（`docs/test_report_r4.md`）——Console 拒绝后状态正确变 `rejected`，但企微侧 `outbound` 为 0，用户收不到任何说明
- **审查方式**：**只审查不修改**；不采信实现方自报，关键结论全部由审查方**自建探针/自行重跑/自行变异**取证（见 §3）

## 1. 结论

**approved = true**

| 项 | 数量 |
|---|---|
| BLOCKER | 0 |
| MAJOR | 0 |
| MINOR | 2（新增，见 §6 MINOR-01/02） |
| INFO | 4（见 §6 INFO-01～04） |
| security_issues | 0 |

修复**正确命中两处根因**：通道层拒绝分支不产出文案、manager 层投递集合不含 `rejected`。两处同时修，拒绝与批准走**同一个 `send()`**（同目标解析、同 `max_segment_chars` 分段、http/长连接两种形态自动适配），`already_decided` 不重发，批准路径无回归。需求要素「审批已拒绝 + 任务摘要 + 审批人 + 单号」四要素在真实长连接链路上逐项实测齐全。

## 2. 代码走查（逐点）

| # | 位置 | 走查结论 |
|---|---|---|
| C1 | `runtime/channels/wecom.py::rejection_notice` | 纯函数、无 I/O；任务文本先折叠空白（`" ".join(text.split())`）再按 300 字截断并加 `…`；`decided_by`/`id` 缺失时**整行省略**（不留空标签）；空文本兜底 `（无内容）`。不含 session_key/凭据/内部报文。 |
| C2 | `wecom.py::approve(approved=False)` | 仍在 `approval_state(current) != "pending"` 时先返回 `already_decided`（不生成 reply/segments），幂等前置判断**未移动**；`decide()` 后才生成 `reply` + `segments=chunk_message(notice, max_chars=self.config.max_segment_chars)`，与批准分支同源规则。 |
| C3 | `manager.py::approve` | 投递集合 `{"executed","failed"} → {"executed","failed","rejected"}`；目标 `chat_type/chat_id/user_id` 仍取 `before`（`decide` 前的审批项快照），未被拒绝动作污染；`delivery` 写入 `result`；`already_decided`/`in_progress`/`already_executed` 不投递。`ok = status in {executed, rejected, already_executed, already_decided, in_progress}` 未变（拒绝仍 200，语义与前端逐字断言一致）。 |
| C4 | `console/api/routes/resources.py::channel_approve` | 仅补 docstring（`rejected` 对称投递 + 重放不重发）；`_APPROVE_HTTP_STATUS["rejected"]=200`、`_APPROVE_MESSAGES["rejected"]` 文案、`delivery=outcome.get("delivery")` 透传均为既有实现，未改动。`decided_by = principal.username` 仍服务端取值（防冒名）。 |
| C5 | 状态机 | 拒绝仍是终态（`approval_state` → `rejected`），无 claim/execute/release 参与；实测模型调用 0 次（§3.1 A8），业务写未发生。 |
| C6 | 并发安全 | 拒绝分支从 `get()` 到 `decide()` **无 await**，判定-决策原子；并发双拒绝实测恰一个 `rejected` + 一个 `already_decided`，且只投递一次（§3.1 C1–C3）。 |
| C7 | 其它通道类型同构 | `ChannelManager.apply_config()` 只接入 `channel_type=="wecom"`；`runtime/channels/` 仅 `wecom.py` 一个适配器（`def approve(` 在该目录仅 `wecom.py:548`，`manager.py:574` 为统一入口）。投递逻辑在 manager 层、与通道类型无关，未来适配器只要返回 `reply` 即自动对称。Console 侧不在本地造消息，无同构缺口。 |
| C8 | 未改动面 | `send()`、`chunk_message()`、`ApprovalStore`、审计、CSRF/RBAC 中间件**零 diff**（`git diff bc05bc0..HEAD -- runtime/channels/wecom.py` 仅新增函数 + 拒绝分支）；契约结构（paths/schema）未变。 |

## 3. 独立验证证据（审查方亲跑，2026-11-22）

### 3.1 自建真实链路探针（不复用实现方探针）— 34/34 PASS

自建 `probe_r4_be_r1.py`（scratch，未入仓）：真实 `create_runtime_app` + 真实 uvicorn 线程 + 真实 Mock 企微 **WebSocket 网关**（`aibot_subscribe`/`aibot_send_msg` 真协议）+ 真实 Mock LLM；两通道：`ch-ws`（仅长连接，`max_segment_chars=80`）、`ch-http`（长连接收 + HTTP 出站发送）。

```text
EXIT=0    total=34  passed=34
A1 rejected 且 ok=True                      A2 outbound 0→2（分段）
A3 delivery{ok:true, mode:ws, sent:2}       A4 含「审批已拒绝」
A5 含任务原文                               A6 含「审批人：qa_tester」
A7 含「审批单号：<uuid>」                    A8 拒绝后模型调用 0→0（未执行）
A9 item.status=rejected                     A10 网关 rejected 帧=[]（markdown 合法）
B1 重复拒绝 already_decided                 B2 outbound 2→2（不重发）
C1 并发双拒绝 = [already_decided, rejected] C2 delta=2=delivery.sent（只投递一次）
C3 另一并发结果无 delivery 键
D1 长任务(max_segment_chars=80) 分 5 段     D2 segs=5=sent=5
D3 拼接 == rejection_notice(item)（零丢失） D4 首段含「审批已拒绝」
D5 365 字任务 → 摘要 300 字 + …             E1 批准仍 executed
E2 批准 delivery.ok=True                    E3 批准模型调用 0→1
E4 批准回执为 Mock 回答（无拒绝文案）
F1 群聊拒绝 delivery.ok=True                F2 群聊回执 chatid=grp-1
F3 群聊回执含拒绝文案（全段）
G1 HTTP 出站形态 mode=http, ok=True          G2 outbound 记录 type=outbound + 拒绝文案
H1 800→300 字截断                           H2 空文本/无审批人/无单号兜底不炸
H3 空白折叠（换行/制表）                    I0 关闭后网关 clients=0
```

关键输出（A 场景真实 `aibot_send_msg` markdown 正文）：

```text
审批已拒绝：本次写操作未执行，未产生任何业务变更。
任务摘要：请删除测试记录 B：R4 拒绝回执
审批人：qa_tester
审批单号：f5e9b0cb-6d21-457f-984a-e121f17e3e66
```

### 3.2 全量回归（一次，终态树）

```text
$ .venv/bin/python -m pytest --junitxml=/tmp/pytest_r4.xml      # addopts 单一 -q
659 passed, 1 skipped, 1 warning in 222.08s   EXIT=0
junit 权威计数：tests=660 failures=0 errors=0 skipped=1
```

与实现方自报（659 passed / 1 skipped / 210.61s）**一致**；基线 651 + 新增 8 = 659 自洽。

### 3.3 定向回归

```text
$ .venv/bin/python -m pytest -o addopts= -q \
    tests/test_bug_r4_002_rejection_receipt.py tests/test_wecom_runtime_wiring.py
45 passed, 1 warning in 18.14s        # 含新增 7 + 长连接 1

$ .venv/bin/python -m pytest -o addopts= -q \
    tests/test_def015_approval_control_api.py tests/test_minor09_channel_atomic.py
14 passed, 1 warning in 10.28s        # 审批控制面/原子 claim 不回归
```

### 3.4 变异验证复核（审查方自行注入，非只读实现方日志）

| 变异体 | 结果 | 与实现方自报 |
|---|---|---|
| M1 `manager.approve` 投递集合去掉 `"rejected"` | **3 failed / 42 passed**（失败的正是 2 个 manager 用例 + 1 个长连接用例） | 自报「3 failed, 5 passed」（8 条新用例口径）→ **一致** |
| M2 `wecom.approve(approved=False)` 还原为裸 `return`（无 reply/segments） | **6 failed / 39 passed** | 自报「6 failed, 2 passed」→ **一致** |
| M3（**审查方新增**）去掉拒绝分支的 `approval_state != "pending"` 幂等前置判断 | **3 failed / 42 passed**（`test_repeated_rejection_does_not_resend`、manager 幂等、长连接幂等） | 实现方未做此变异 → 审查方补足：**幂等也有真回归守护** |
| 还原（`git checkout --`） | **45 passed**，`git status` 为空 | — |

结论：断言对两处根因 + 幂等判断均敏感，red→green 可复现。

### 3.5 契约核对（自行重导出）

```text
$ .venv/bin/python scripts/export_openapi.py --output /tmp/openapi_head.json
wrote /tmp/openapi_head.json (83 paths)
$ diff <(json.tool 重导出) <(json.tool docs/contracts/openapi.json)   → 0 行差异
sha256 仓库副本   docs/contracts/openapi.json            = b87f3ced…61c03
sha256 项目根副本 /opt/data/projects/flash-agent/docs/contracts/openapi.json = b87f3ced…61c03  → 逐字节一致
```

`bc05bc0..HEAD` 契约 diff **仅 1 行 description**（approve 端点补拒绝语义），paths/schema/字段**零变化**；`ChannelApproveOut.delivery` 为既有字段，前端契约不受影响。

### 3.6 失败态语义取证（MINOR-01 证据，审查方自建）

出站网关不可达（dead port）时：

```json
reject_with_dead_gateway: ok_flag=true, status="rejected",
  delivery={ok:false, mode:"http", sent:0, error_code:"OUTBOUND_REQUEST_FAILED"},
  reply_present=true, runner_calls=[]
reject_replay_after_failed_delivery: status="already_decided", has_delivery=false
approve_with_dead_gateway（对照）: ok_flag=true, status="executed",
  delivery={ok:false, ... "OUTBOUND_REQUEST_FAILED"}, runner_calls=["请创建测试记录 D"]
```

## 4. 重点核销表（任务 §重点）

| 核销项 | 结果 | 证据 |
|---|---|---|
| 真实协议链路：拒绝 → outbound 有拒绝说明 | ✅ | §3.1 A2/A3（真实 `aibot_send_msg`/markdown，gateway outbound 记录） |
| 文案要素齐全（已拒绝 + 任务摘要 + 审批人 + 单号） | ✅ | §3.1 A4–A7 逐项断言 + 真实正文 |
| 重复拒绝不重发 | ✅ | §3.1 B1/B2；§3.4 M3 证明有真回归守护 |
| 批准路径不回归 | ✅ | §3.1 E1–E4（executed + 结果投递 + 模型真执行）；§3.3 审批控制面 14 passed |
| 拒绝不执行写任务 | ✅ | §3.1 A8（模型调用 0→0）、runner_calls=[]（§3.6） |
| 并发双拒绝只投递一次 | ✅ | §3.1 C1–C3（审查方新增场景） |
| 同分段规则（长文案多段、零丢失、顺序） | ✅ | §3.1 D1–D5；仓库用例 `…covers_all_segments` |
| 群聊（group）拒绝目标解析 | ✅ | §3.1 F1–F3（chatid=grp-1） |
| 其他通道类型同构核查 | ✅ | §2 C7（仅 wecom 适配器；投递在 manager 层与类型无关） |
| 全量 pytest 一次 | ✅ | §3.2（659 passed / 1 skipped / exit 0，junit 660） |
| 契约如有变核对 | ✅ | §3.5（83 paths；重导出=仓库=项目根逐字节一致；仅 description 变更） |
| 变异两处转红 | ✅ | §3.4 M1/M2 复现一致 + M3 补幂等变异 |
| 新发现问题分级 | ✅ | §6（2 MINOR + 4 INFO） |
| 安全审查 | ✅ | §5（security_issues=0） |

## 5. 安全审查清单

| 项 | 结论 |
|---|---|
| SQL 注入 / 新 SQL | N/A（无 SQL 变更；审批存储为 JSON 落盘） |
| 认证与权限（approve API） | 未变：`require_global(CHANNELS_WRITE)` + CSRF 中间件；§3.3 用例通过 |
| `decided_by` 防冒名 | 未变：路由仍取 `principal.username`，body 同名参数不采信 |
| 敏感信息硬编码 / 泄漏 | 无。回执只含用户自己的任务摘要、审批人用户名、审批单号；不含 secret/session_key/内部错误 |
| 越权投递 | 回执目标取审批项自身的 `chat_type/chat_id/user_id`，拒绝动作不能改目标（`decide()` 只改状态）→ 无跨会话投递面 |
| 错误信息暴露细节 | 投递失败仅暴露 `error_code` + 异常类名到 `delivery`，不含响应体/堆栈 |
| 输入处理 | 任务文本折叠空白 + 截断，无拼接 SQL/命令；无 eval/exec |
| 审计 | 未改动；拒绝成功路径既有 `outcome=success, status=rejected` |

**security_issues = 0**

## 6. 新发现问题分级

### MINOR-01（新）：回执投递失败时对外仍是「成功」，且重放不补发 → 拒绝说明可能永久丢失

- **证据**：§3.6（审查方自建 dead-gateway 探针）。拒绝成功、`reply` 已生成，但 `delivery.ok=false`（`OUTBOUND_REQUEST_FAILED`, `sent=0`）时：
  - manager 返回 `ok=true`；Console 路由 `_APPROVE_HTTP_STATUS["rejected"]=200` → **HTTP 200 + 审计 `outcome=success`**；
  - 操作者若只看状态码/状态字段，会认为「用户已收到拒绝说明」；
  - 再次拒绝 → `already_decided`（409）且**不带 delivery、不重试投递** → 用户侧永久缺失该回执。
- **影响**：可观测性/可靠性缺口（非数据一致性缺陷，业务写确实未发生）。注意这是 `approve` 路径**既有语义**（dead gateway 下批准同样 200 + `delivery.ok=false`，见 §3.6 对照组），本次只是把该语义扩展到新增的拒绝回执上，故判 MINOR 而非 MAJOR。
- **建议**（不阻塞本卡）：`delivery.ok=false` 时在响应中显式降级（如 `delivered:false` / `warning:DELIVERY_FAILED`）并让审计记 `outcome=partial`；或给 `rejected` 提供一个受限的「重发回执」动作（仅当 `delivery.ok=false` 且未 `executed`）。不要简单让重放自动重发，否则与幂等/防打扰冲突。

### MINOR-02（新）：修复日志对契约 diff 的表述与终态树不符

- `docs/fix_log_backend_bug_r4_002_20261122.md` §2「不改动的东西」写：「重新导出 OpenAPI 后 `git diff` 为空，故契约文件无 diff」。
- 实际终态树 `docs/contracts/openapi.json` **有 1 行 diff**（`7f62b3f` 给 approve 端点补拒绝语义 description）。结构（paths/schema）确实无变化，但「git diff 为空」在终态树不成立，后续复核者按日志核对会困惑。
- **建议**：改为「结构无变化（paths/schema 未变），仅补端点 description 一行」。

### INFO-01：分段续段以换行开头（拒绝回执多段时首行为空行）

`chunk_message()` 在窗口内最后一个 `\n` 处切分，并把该 `\n` 留给下一段，因此第 2 段起正文以换行开头（§3.1 A4 拼接文本可见 `…审批人：qa_tester\n\n审批单号：…`）。属**既有**函数行为（批准长回复同样如此），本次拒绝回执沿用它；企微侧表现为每条后续消息首行空行，纯观感。

### INFO-02：拒绝回执向会话暴露审批人用户名与完整审批单号

需求明确要求回执含「审批人」与「单号」，实现如实满足。但在**群聊**场景（§3.1 F），这些信息对群内所有成员可见；若审批人是内部运维账号，可能不希望终端用户看到。建议产品确认口径（如需弱化可改为「审批人：管理员」+ 短单号）。

### INFO-03：前端 dev mock 与后端新行为有偏差（不属本卡范围）

实现方在日志 §5 主动披露：`frontend/.../src/mocks/handlers/resources.ts` 的 approve `delivery` 仍只在批准分支赋值。仅影响前端离线开发，不参与真实链路；交由前端卡处理即可。

### INFO-04：`segments` 在通道层与 manager 层各算一次

`wecom.approve()` 已按 `max_segment_chars` 产出 `segments`，但 manager 投递时用 `result["reply"]` 再经 `send()` 用同一函数/同一上限重算。当前参数一致，结果一致（§3.1 D2/D3 实测 `sent == len(segments)`）；若将来两侧上限来源分叉会静默不一致，建议 manager 直接消费通道层 `segments` 或加一致性断言。

## 7. 测试缺口汇总

1. 无「投递失败」用例：`delivery.ok=false` 时的对外语义（HTTP 200 / 审计 success / 重放不补发）没有被断言（MINOR-01 的直接盲区）。
2. 新增用例未覆盖**并发双拒绝**（审查方探针 C1–C3 已证实现正确，建议固化到仓库用例，成本极低）。
3. 契约仅靠「重导出无 diff」守护，无用例断言 approve 端点 description 含拒绝语义；现有 `test_def015_*` 覆盖行为层已足够，风险低。

## 8. 正面观察

- 两处根因**同一次修全**（通道层产文案 + manager 层投递），缺任一处用户仍收不到说明——根因分析到位；
- 复用既有 `send()` 而非新建投递通道：目标解析、分段、http/长连接两种形态、失败结构、`outbound_sent` 计数**自动一致**，没有第二套语义；
- 幂等前置判断位置未被移动（`decide()` 之前），拒绝与批准共用同一状态机，无新状态；
- 拒绝**不触碰** claim/execute/release，写操作零副作用（审查方实测模型调用 0）；
- 实现方证据链（改前红 / 改后绿 / 两处变异 / 全量 / 契约）与审查方独立复跑**全部一致**，且主动披露前端 mock 与日志口径的边界，可复核性高。

## 9. 工作区与清理

- 审查期间仅临时改 `runtime/channels/manager.py` / `runtime/channels/wecom.py` 做 3 次变异，均以 `git checkout --` 还原，`git status --short` 为空；`git diff` 无残留。
- 探针脚本与输出写在 `/opt/data/profiles/backend_reviewer/cache/scratch/`（`probe_r4_be_r1.py`、`probe_r4_be_r1_delivery_fail.py`），临时状态目录跑完即删；未起长期容器；**未 push**。
- `scripts/export_openapi.py` 重导出产物与仓库副本逐字节一致（未产生 diff）。

## 10. 附录：审查方探针关键输入/输出

```text
# 探针 A（真实长连接，max_segment_chars=80）
push(text="请删除测试记录 B：R4 拒绝回执", user_id="u1", msg_id="be-a1")
manager.approve("ch-ws", approval_id=<uuid>, approved=False, decided_by="qa_tester")
→ status=rejected, delivery={ok:true, mode:ws, sent:2}, model_calls 0→0
→ gateway.outbound[-2:] 拼接 == rejection_notice(item)（388 字场景零丢失，D3）

# 探针 B（dead gateway）
→ status=rejected, ok_flag=true, delivery={ok:false, error_code:"OUTBOUND_REQUEST_FAILED", sent:0}
→ 重放 status=already_decided, has_delivery=false
```

**最终判定：approved = true（0 BLOCKER / 0 MAJOR / 2 MINOR / 4 INFO / security_issues=0）**；
MINOR-01/02 建议随下一轮小改动处理，不阻塞本次交付与下游卡片。
