# 证据包 — v1.1.1 FIX-F3P0 企微文本指令审批（解当前审批阻断）

- **卡片**：kanban `t_8f69926e`（backend_dev）
- **分支**：`v1.1.1/fix-f3p0`，基线 backend `main@b81a007`，HEAD 见 `git log`（未 push、main 未动）
- **需求来源**：`docs/requirements_v1.2.md` F3「精确问题场景」；设计 `docs/design/v1.2/03_wecom_approval_card.md`
  （P0 文本指令审批；D7 approvers 映射 / D10 TTL 900s / D11 P0 即发布门槛）
- **纪律**：只 add 本卡路径；未 push；未触碰 main 与前端；宿主机无临时容器；证据里 0 真实口令

## 1. 根因（A/B 实测复现，不是推断）

企微入站**没有审批命令路由**：`WeComChannel.handle()` 把所有文本（含「批准 <id>」/「/approve <id>」）
交给 channel runner → agent LLM 当普通消息。真实审批链路是
`POST /api/v1/channels/{id}/approve`（Console，`channels:write` + CSRF）→ `CHANNEL_COMMAND(approve)`
→ `WeComChannel.approve()` → `ApprovalStore.decide()` 落库 → 批准时签审批凭据重放固化的
`local_exec` 调用。企微文本不经过这条链路 → 人类批复从未落库 → `local_exec` 恒被拦。

A/B 探针（`probe_ab.py`，同一段脚本、同一场景，仅换被测树）：

| 观测项 | 基线 `main@b81a007` | 本卡 `v1.1.1/fix-f3p0` |
|---|---|---|
| 收到「批准 <id>」后的 `handle()` 状态 | `approval_required`（指令被当新写任务又挂起一条） | **`approval_executed`** |
| 「批准 <id>」是否被喂给 runner/LLM | **是**（`runner_texts` 里出现该文本） | **否**（runner 只收到「授权重放」调用） |
| 审批项状态 / `executed` | `pending` / `false` | **`approved` / `true`** |
| 审批凭据重放次数 | 0 | **1**（只执行一次） |
| 决策人 / 决策来源留痕 | 无（`decided_by=null`） | **`decided_by=ZhuJun`、`decided_via=wecom_command`** |
| 挂起回执里的批准入口 | 只打印 `approval_id`（人类只能猜 `/approve`，而无处理器） | 「回复 **批准 &lt;id&gt;** / 拒绝 &lt;id&gt;」（15 分钟内有效） |
| 待审批项数量（挂起 1 + 指令 1 之后） | 2（指令文本反而新增一条） | 0 |

原始输出：`ab_baseline.json`、`ab_fixed.json`（含 `wecom_module` 路径，可核验跑的是哪棵树）。
用例内的行为级证伪：`tests/test_v111_f3p0_wecom_text_approval.py::test_baseline_command_text_goes_to_llm_and_never_lands`
（monkeypatch 摘掉 `parse_approval_command` → 指令进 runner、原审批仍 `pending`、pending 数变 2）。

## 2. 修复内容

`runtime/channels/wecom.py`（+`shared/protocols/channel_schema.py`、`console/api/schemas.py`）：

1. **入站命令路由**（`handle()` 文本入口最前面，早于 runner）：识别
   `批准/同意/通过/拒绝/驳回 <approval_id>`，兼容 `/approve`、`/reject`、`APPROVE`、`DENY`；
   单号须为 6~64 位 `[A-Za-z0-9_-]` 且动作词在句首 → 「批准这个方案」「帮我拒绝供应商」
   「approve all」**不误吞**（仍进 agent）。命中即 `await self.approve(...)`：
   **与 Console 审批同一个函数/同一状态机/同一审批凭据**，不是第二条执行路径。
2. **审批人校验**（D7 最小实现）：新 Channel 设置 `approvers`（`["企微userid=Console用户名", …]`），
   名单外 → 回执「你不在本通道审批人名单内」+ 审批保持 `pending`；未配置 → 回落既有
   `allowed_users`（升级后开箱可用；空白名单仍在更早的 `_allowed` fail-closed）。
3. **防重放 / 终态不可翻转 / TTL**：非 `pending` 一律 `already_decided`（不重复执行，复用
   `claim()` 原子性）；审批项落 `expires_at`（新设置 `approval_ttl_seconds`，默认 900，60~86400），
   超期指令拒绝。历史审批项无 `expires_at` 时按 `created_at + ttl` 现算（无需迁移）。
4. **审计留痕**：审批项新增 `decided_via=wecom_command`、`decided_actor`（企微 userid）、
   `decision_msg_id`、`expires_at`，随 `wecom_approvals.json` 落盘，并经
   `GET /api/v1/channels/{id}/approvals`（`ChannelApprovalOut` 新增同名字段）可核验
   「谁在企微批了什么」；终态回执按 AUD-007 补记会话历史（与 Console 审批同口径）。
5. **回执文案**：`approval_notice` **首段**给出 `approval_id` + 「回复 批准 &lt;id&gt;」+ 有效期
   （旧文案只有单号，人类只能猜出无效的 `/approve`）。放首段是为了按 `max_segment_chars`
   分段后可操作行不会被挤到第二段。

## 3. 契约同步

`scripts/export_openapi.py` 重导**双副本**（108 paths）：`docs/contracts/openapi.json`（仓库）与
项目级 `docs/contracts/openapi.json`。
`tests/test_openapi_contract_sync.py` 在等价布局的隔离树里 **2 passed**（`contract_sync.log`）：
仓库副本 + 项目级副本都与 live app spec 一致（新增 `approvers` / `approval_ttl_seconds` 与
`ChannelApprovalOut.{expires_at,decided_via,decided_actor}`）。

> 说明：在共享 checkout 的 worktree 里直接跑该用例时，第二个参数路径会指向**共享仓库自身的
> `docs/contracts/openapi.json`**（当时停在别的卡的分支上，含 `:purge` 路由）→ 环境性假红。
> 因此改为把同一 HEAD 检出到 `<root>/backend/wt` 并把项目级副本放到 `<root>/docs/contracts/`，
> 精确复刻真实仓库的相对布局后取绿（产物即 `contract_sync.log` 里的两个 PASSED 路径）。

## 4. 用例与矩阵

| 文件 | 内容 |
|---|---|
| `targeted.log` | 新增 32 例 + 审批/企微同族回归：**150 passed**（见 §5 的 1 红根因与修复） |
| `targeted_rerun.log` | 修 `approval_payload` 键集断言后：**192 passed**（新增 + `test_audit_tool_chain_approval`/`test_wecom_channel`/`test_bug_r3_001`/`test_wecom_runtime_wiring`/`test_def014`/`test_wecom_media_inbound`/`test_aud004_005`/`test_approval_credential_canonical`/`test_approval_alias_execution_r3`/`test_sec008`） |
| `targeted_gates.log` | 静态门禁同族：`test_sec005_audit_before_after` / `test_rt001_sec005_r1_majors` / `test_m08_m11_contract` / `test_minor11_openapi_alignment` / `test_console_api` / `test_config_center` / `test_config_url_validation` → **46 passed, 2 skipped** |
| `postgres_matrix.log`（+`matrix_summary.txt`） | **PG 全量矩阵（验收口径，0 failed）**：**1507 passed / 8 skipped / 0 failed**（975.99s），隔离树 `…/scratch/f3p0/confsync/backend/wt` @ `ae310d5`（契约双副本路径在该布局下与真实仓库同构） |
| `postgres_matrix.xml` | 同一轮矩阵的 JUnit（1507 tests，交叉核对计数，不靠日志末行） |
| `postgres_matrix_worktree_layout.log` | 首轮矩阵（本卡 worktree 布局）：1506 passed / 8 skipped / **1 failed**，唯一红是下文 §3 的环境性契约路径假红 |
| `postgres_matrix_run1_canary_flake.log` | 契约修正后的第二轮：1506 passed / 8 skipped / 1 failed = `test_groups_canary::test_canary_member_not_ready_stops_expansion`（本卡未触碰 canary/channel 配置链路） |
| `canary_isolated_rerun.log` | 该用例隔离复跑 **4 passed** → 既有顺序/时序抖动，非本卡引入；第三轮全量即 0 failed |
| `credentials_scan.log` / `credentials_scan_whole_tree.log` | 凭据零泄漏：改动面 17 文件 788,493 B + 全后端树 1,214 文件 22,463,204 B → **0 命中**（7 个真实取值） |
| `probe_ab.py` / `ab_baseline.json` / `ab_fixed.json` | §1 的 A/B 探针与原始输出 |

新增用例覆盖（`tests/test_v111_f3p0_wecom_text_approval.py`，32 例）：
指令解析（10 例，含中英/全角/尖括号/别名）+ 业务话术不误吞（8 例）+ 基线证伪 +
批准落库执行一次 + 重放不重复执行 + 拒绝不执行 + 别名同路 + 非审批人拒绝（且名单内可批）+
未配置回落 allowed_users + TTL 过期拒绝 + 未知单号如实回执 + 回执文案可解析 + 审批项落有效期。

## 5. 结果数字

- **PG 全量矩阵**（隔离 worktree `…/scratch/f3p0/confsync/backend/wt`，HEAD `ae310d5`，真实 PG）：
  **1507 passed / 8 skipped / 0 failed**（975.99s；`postgres_matrix.log` + `postgres_matrix.xml`）。
  三轮取数的归因：① 本卡 worktree 布局 1506P/8S/**1F**（唯一红=共享 checkout 的项目级契约副本路径，
  见 §3）；② 契约布局修正后 1506P/8S/**1F**（canary 用例时序抖动，隔离复跑 4/4 绿，
  `canary_isolated_rerun.log`）；③ 第三轮 **0 failed**（验收数字）。
- 定向：192 passed（`targeted_rerun.log`）；门禁 46 passed / 2 skipped（`targeted_gates.log`）；
  契约 2 passed（`contract_sync.log`）；**0 failed**。
- 首跑 `targeted.log` 的 1 红是**本卡扩展 `approval_payload` 触发既有精确键集断言**
  （`test_audit_tool_chain_approval.py::test_approval_payload_exposes_risk_level_and_pending_tools`
  断言字段集相等）→ 同一提交 `ae310d5` 补齐该断言（新字段已随契约导出），复跑即绿；
  不是放宽断言（新增字段仍在集合里、且 `test_wecom_channel` 的子集断言保持原样）。

## 6. 已知边界（诚实说明，非本卡缺陷）

1. **决策权限不经过 Console RBAC**：本卡按「最小修复解阻断」在 Runtime 内完成决策，授权依据是
   Channel 设置 `approvers`（未配置回落 `allowed_users`）。设计 §4.2/§6.4 的
   「Runtime → Console `/runtimes/self/channel-approvals:decide`（设备凭据 + `channels:write`
   + 四眼）」属 v1.2 F3 P1；届时审计会落到 `fa_audit_events` 的 `channel.approve`。
2. **TTL 只作用于企微文本指令**：审批项落 `expires_at`，但 Console 审批链路行为不变（RBAC +
   CSRF + 审计仍强制），`expired` 派生状态与列表展示按设计 D10 留给 v1.2。
3. **群聊语义沿用既有门禁**：`allowed_groups` / `require_mention` 在 `_allowed` 先行判定，
   群内审批同样需要 @机器人（与既有聊天口径一致）。
4. 长任务（agent 真跑）期间与既有消息处理一样占用长连接读循环（本卡未改变该执行模型）。
