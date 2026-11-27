# 工程日志：v1.1.1 FIX-F3P0-fix（R1 MAJOR-1 + 6 MINOR 收口）

- **卡片**：`t_2730a8e3` [v1.1.1][FIX-F3P0-fix] failed 企微重试 MAJOR + MINOR
- **分支**：`v1.1.1/fix-f3p0`（基线 `057ff5a`，未 push、main 未动）
- **修复 commit**：`5ac1af5`；证据 commit：本文件所在 commit
- **审查依据**：`docs/code_review_report_v111_fix_f3p0_r1.md` §6 MAJOR-1 + §7 MINOR-1~6 + §9 security MINOR-3
- **改动面**：7 文件 / +722 / −28（产品代码 4：`runtime/channels/wecom.py` +214、
  `runtime/channels/manager.py` +5、`shared/protocols/channel_schema.py` +64、
  `console/api/schemas.py` +4；契约 1：`docs/contracts/openapi.json` +15/−2；
  用例 2：新增 `tests/test_v111_f3p0_fix_r1_failed_retry.py` 445 行 + 既有精确键集断言补 1 键）

## 1. MAJOR-1：`failed` 是可重试态，不是终态

**现象（复审亲跑）**：批准一次后 runner 失败 → `approve()` 走 MAJOR-01 失败路径，
`release()` 置 `failed=true/claimed=false`（存储状态仍 `approved`，派生状态 `failed`）；
回执明示「可再次回复『批准 <id>』重试」；用户照做 → 入站前置闸门 `if state != "pending"`
命中 → `approval_already_decided`（「当前状态：failed」）。Console 同一 id 却可重试并执行
1 次 —— 企微内**没有任何恢复路径**，回执主动把人类引向死路。

**修复**（`runtime/channels/wecom.py`）：

| 点 | 改动 |
|---|---|
| 状态闸门 | `if state not in {"pending", "failed"}` —— `failed` 与 `pending` 一样放行到 `self.approve()`（同一 `WeComChannel.approve()`：`decide` 幂等 → 原子 `claim` 重新领取（`release()` 已释放）→ 重签审批凭据 → 重放固化调用），真终态 `executed`/`rejected`/执行中仍 `ALREADY_DECIDED` |
| 决策留痕 | 只在**本次真的产生决策**（批准前存储状态仍是 `pending`）时写 `record_decision_source`：重试者不覆盖首次决策人的 `decided_actor` / `decision_msg_id`（复审 §10.1 的「审计串台」隐患） |
| 事件流 | `approval_command` 事件新增 `retry` 标记（`state == "failed"`），失败 → 重试 → 成功的时间线可核对 |
| `no_runner` 分支 | 回执原本也写「请稍后回复『批准 <id>』重试」，随同一修复真正可重试（复审 `probe_main4.py` 指出的第二处） |

「只执行一次」语义不变：`claim()` 仍只放行第一个调用者（并发两条指令仍一 `executed` 一
`already_decided`）；执行成功后 `executed=true` 是真终态，后续指令一律 `already_decided`；
重复 `msg_id` 由 `DedupeStore` 先拦。

## 2. MINOR 处置（逐条：修复 / 豁免）

| # | 复审问题 | 处置 | 落点 |
|---|---|---|---|
| MINOR-1 | 有效期文案用配置 TTL 而非剩余时间；`extend()` 不刷新 `expires_at`；`approval_payload` 对历史项返回 `expires_at=null` | **修复** | 新增 `approval_remaining_seconds()`；`approval_notice()` 用真实剩余时间（已过期如实写「已过期，请重新发起任务后再审批」，时间不可解析时退回配置 TTL 保持开箱文案）；`ApprovalStore.extend()` 重新计时；`approval_payload(item, ttl_seconds=...)` 为历史项派生 `expires_at`（9 处 runtime 调用点 + manager 列表传入 `approvals.ttl_seconds`） |
| MINOR-2 | 拒绝类分支只打日志，不进可检索事件面 | **修复** | 新增 `_log_approval_denial()`，`APPROVAL_NOT_FOUND` / `NOT_APPROVER` / `ALREADY_DECIDED` / `APPROVAL_EXPIRED` 四个分支各 append 一条 `approval_command_denied` 事件（`reason` / `user_id` / `approval_id` / `state` / `msg_id` / `trace_id`）。Console `fa_audit_events` 的 `channel.approve(source=wecom)` 仍属 v1.2 F3 P1（复审 INFO-1 同口径） |
| MINOR-3（security） | `approvers` 条目无格式/存在性校验，`decided_by` 可能指向不存在的账号 | **部分修复 + 登记豁免** | 修复：`shared/protocols/channel_schema.py::_validate_approvers()` 保存侧格式校验与规范化（`userid` 或 `userid=Console 用户名`，userid 不含空白、只允许一个 `=`、空白条目丢弃，非法条目 400 `INVALID_CHANNEL_SETTING`）；审批项/`approval_payload`/`ChannelApprovalOut`/契约新增 `decided_by_verified`（裸 userid 或回落 `allowed_users` 时为 `false`，禁止把配置字符串当真实账号审计）。**豁免**：Console 账号**存在性 / status=active / `channels:write`** 校验需要 Console DB+RBAC 上下文（Runtime 侧无法判定），按复审 §8 INFO-1 与设计 §4.4 归 v1.2 F3 P1；`decided_by_verified=false` 已把不可核验性显式暴露给审计方 |
| MINOR-4 | `approvers` 与 `allowed_users` 取交集，写错人静默 `ignored` | **修复** | 同一校验器内：`approvers` 的企微 userid 必须 ⊆ `allowed_users`，否则保存时 400 并指出缺失 userid（`allowed_users` 留空 = FIX-D9 放行所有入站用户，此时不做交叉校验） |
| MINOR-5 | 「同意 20241127」这类业务话术被审批路由吞掉（只回「未找到审批单」） | **修复** | 单号不存在且形如业务数字（≥6 位纯数字，uuid4 不可能是这种形态）时 `_handle_approval_command` 返回 `None`，`handle()` 回落 agent（消息照常进 runner）；uuid 形态的未知单号仍如实 `approval_not_found`（保留 INFO-4 的有界存在性探测口径） |
| MINOR-6 | 项目级共享契约副本被并行卡覆盖 | **登记豁免（有实测证据）** | 本卡仓库副本已重导并与 live spec 逐字节一致（`test_openapi_contract_sync` 仓库副本用例 passed）；项目级 `/opt/data/projects/flash-agent/docs/contracts/openapi.json` 当前**缺本卡 33 个叶子**（`approval_ttl_seconds` / `approvers` / `expires_at` / `decided_via` / `decided_actor` / `decided_by_verified`），且**含 FIX-D9 的 6 处 `allowed_users` 描述改写**（未合入本卡分支的另一张卡）。两个分支的并集**无法由任一根树单独导出**，按复审 §7 MINOR-6 结论由合并/发布流程统一重导；本卡不改写该共享文件以免回退 FIX-D9 的契约内容 |

## 3. 证伪（基线 057ff5a → 修复树）

新用例 `tests/test_v111_f3p0_fix_r1_failed_retry.py`（20 例）原样拷进基线 worktree
`scratch/r1base`（`git worktree add --detach … 057ff5a`）：

| 树 | 结果 | 关键证据 |
|---|---|---|
| 基线 `057ff5a` | **16 failed / 4 passed** | MAJOR-1：`HandleResult(status='approval_already_decided' … reason='ALREADY_DECIDED')`、回执「审批单 … 已处理过（当前状态：failed），本次「批准」不会改变结果」；MINOR-5：`approval_not_found` 吞掉「同意 20241127」；MINOR-1/2/3/4 各断言红 |
| 修复树 `5ac1af5` | **20 passed** | `approval_failed` → 回执含「可再次回复『批准 <id>』重试」→ 重试 `approval_executed`、`runtime.executed == [PENDING_CALL]`（**恰 1 次**）、凭据重签 2 次；再批 `already_decided` 且执行数不变；`decided_actor`/`decision_msg_id` 仍是首次决策人 |

日志：`docs/evidence/v111_f3p0_fix_r1/baseline_red_057ff5a.log`（基线红）、
`new_tests_fixed.log`（修复树 20 passed）。

## 4. 回归

| 范围 | 结果 |
|---|---|
| 定向：审批/企微/审计同族 18 文件（`test_wecom_*`、`test_approval_*`、`test_aud007_*`、`test_audit_tool_chain_approval`、`test_def014/015_*`、`test_sec005_*`、`test_sec008_*`、`test_rt001_sec005_r1_majors`、`test_channels_scope_limits` + 本卡新用例），真实 PG env | **273 passed / 1 skipped / 0 failed**（72.62s） |
| 精确键集断言更新后复跑（`test_audit_tool_chain_approval` + `test_wecom_creation_defaults` + `test_wecom_runtime_wiring` + 新用例） | **86 passed / 0 failed**（29.86s） |
| PG 全量矩阵（等价仓库布局 `scratch/r1/confsync/backend/wt` + `confsync/docs/contracts`，真实 PG 16） | 见 §5 |

唯一既有断言改动：`test_audit_tool_chain_approval.py::test_approval_payload_exposes_risk_level_and_pending_tools`
的 `approval_payload` 精确键集**新增** `decided_by_verified`（新增键，非放宽/删除断言）。

## 5. PG 全量矩阵 / 契约 / 凭据

- PG 矩阵：**1535 collected / 1527 passed / 8 skipped / 0 failed / 901.93s**（真实 PG 16，
  `-m "not sqlite_only"`，JUnit `tests=1535 failures=0 errors=0 skipped=8` 交叉核对）。
  8 skip 全为环境门控：7 条需 `pg_dump`/`pg_restore` 客户端 + 1 条平台符号位；
  与复审 1515 collected 的差值即本卡新增 20 例。
- 契约：`scripts/export_openapi.py` 重导后仓库副本与 live spec 一致
  （`test_openapi_contract_sync` **2 passed**：仓库副本 + 等价布局项目级副本）；
  diff 纯增量（`ChannelApprovalOut.decided_by_verified` + `approvers` 描述），无路径增删。
- 凭据：复用 `docs/evidence/v111_f3p0/scripts/leak_check.py` 扫描本卡改动面 + 证据包
  （真实 secret 取值逐字节比对），**0 命中**。

## 6. 纪律

- 只 `git add --` 本卡 7 个路径；未 push、未改 main、未触碰前端。
- 未改动 `v1.1.1/fix-be` / `v1.1.1/fix-d9` 等其它分支工作树（导出脚本误写到主仓
  `docs/contracts/openapi.json` 后已 `git checkout --` 还原，见证据 README §纪律）。
