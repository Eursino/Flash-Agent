# 修复日志：AUD-004 白名单 fail-closed + AUD-005 degraded 配置自愈（2026-11-24）

- 卡片：`t_a9a16bb2`（后端 / P1）
- 审计来源：`docs/requirements_coverage_audit.md` AUD-004 / AUD-005（§0 缺口表、§E1b 实测）
- 需求条款：`FlashAgent_Requirements_v1.0` §6.4「Channel / allow_from：身份格式校验，**禁止默认任意用户**」；
  §7 配置中心「坏配置不得让设备永久卡死」
- 工作目录：`backend/flash-agent-backend`

## 1. 根因

| 编号 | 根因（修复前代码） | 效果 |
|---|---|---|
| AUD-004 | `runtime/channels/wecom.py::WeComChannel._allowed`：`if self.config.allowed_users and user not in ...` —— 空列表短路为「放行」 | 未配置白名单的通道，任何企微用户消息都被完整处理（ack + 模型调用） |
| AUD-005 | `console/control/plane.py::ControlPlane._collect_config_pushes`：`db.query(Runtime).filter(Runtime.status == "online")` | 一份坏配置把 Runtime 打成 `degraded` 后，Console 不再下发任何配置；发布修复版本 / rollback / reapply 全都到不了设备 → 不自愈死锁，只能人工改库 |

## 2. 修复

### 2.1 AUD-004：空白名单 = 未配置 = fail-closed（`runtime/channels/wecom.py`）

- 新增 `ALLOWED_USERS_UNCONFIGURED_NOTICE = "通道未配置允许用户，请联系管理员"`。
- `_allowed()` 先规整白名单（去空白、丢弃空白条目）：
  - **空** → `(False, "ALLOWED_USERS_UNCONFIGURED")`；
  - 非空且用户未登记 → `(False, "USER_NOT_ALLOWED")`（**既有语义不变**）。
- `handle()` 对 `ALLOWED_USERS_UNCONFIGURED` **如实回执**（`status="rejected"`，`segments=[通知]`，
  按 `max_segment_chars` 分段），并只打一条 WARNING（含通道名，避免被扫描时刷屏）。
  非空名单下未登记用户仍然是「静默忽略」（0 回执 0 模型调用），与审计 WC-003 的既有证据一致。

> 为什么不在「通道创建时强制必填」：创建期强校验会让既有通道/既有 API 客户端（以及大量用例）
> 立刻 400，并使「先建通道、再配白名单」的运维流程不可用；而安全结论由 **Runtime fail-closed**
> 保证——配置为空时无论谁创建、库里有几条通道，入站一律拒绝。契约描述同步改为 fail-closed，
> 前端/运维据 `GET /api/v1/channels/settings-schema` 即可看到「留空 = 拒绝全部入站」。

### 2.2 AUD-005：degraded 也下发配置（`console/control/plane.py`）

```python
runtimes = db.query(Runtime).filter(Runtime.status.in_(["online", "degraded"])).all()
```

- `degraded` 的 Runtime 控制连接仍在（真正断连的已被同一次 tick 的 `_sweep_offline` 置 `offline`），
  因此修复版本可达 → 设备应用后 `mark_applied` 把状态写回 `online`，形成自愈闭环。
- `offline` 仍不下发（设备收不到命令，下发只会制造 ACK 超时与重试噪音）。
- 对 degraded 的下发额外打一条 INFO（runtime / desired / applied），自愈尝试可追溯。

### 2.3 契约（`shared/protocols/channel_schema.py` + OpenAPI 契约副本）

- `allowed_users` 描述：「留空 = 未配置（fail-closed）：拒绝全部入站并回执…绝不放行任意用户（需求 §6.4）」。
- 重新导出 `docs/contracts/openapi.json`（仓库副本 + 项目级 `../../docs/contracts/openapi.json`），
  `tests/test_openapi_contract_sync.py` 两处副本均通过。

## 3. 效果级验证（非 mock 被测函数）

### 3.1 AUD-004

| 用例 | 断言 |
|---|---|
| `tests/test_wecom_channel.py::test_empty_whitelist_fails_closed_with_honest_receipt` | 空白名单 → `status=rejected`、`reason=ALLOWED_USERS_UNCONFIGURED`、回执文案精确匹配、**runner 调用次数 = 0** |
| `tests/test_wecom_channel.py::test_whitespace_only_whitelist_is_treated_as_unconfigured` | 只有空白的条目等同未配置 |
| `tests/test_wecom_channel.py::test_non_empty_whitelist_semantics_unchanged` | 非空白名单：未登记用户 0 回执 0 模型调用；登记用户正常处理 |
| `tests/test_wecom_runtime_wiring.py::test_empty_allowed_users_rejects_inbound_over_long_connection` | **真实长连接协议链**（aibot 回调注入 → ChannelManager → WeComChannel → 原 req_id 回包，企微网关为协议级 Mock）：空白名单下用户只收到「通道未配置允许用户，请联系管理员」，runner 0 调用，`rejected=[]` |

### 3.2 AUD-005

`tests/test_audit_aud004_005.py::test_degraded_runtime_receives_fix_and_converges_online`
走真实控制面链路（真实 DB / 真实 Envelope / Hub + ControlPlane + handlers，设备侧用进程内
FakeWebSocket 驱动）：

1. 基线版本已应用（`online`）；
2. 坏配置应用后心跳上报 `components.channels=error` → Console 置 `degraded`；
3. 发布修复版本 → `plane.tick()` 必须下发 `CONFIG_DESIRED(修复版本)`（修复前永不出现）；
4. 设备按双阶段协议 `CONFIG_FETCH → CONFIG_PREPARED → CONFIG_APPLIED`（哈希 = 合并后有效配置哈希）；
5. 收敛断言：`status=online`、`applied=desired=修复版本`、`assignment=in_sync`、版本终态 `applied`；
6. 稳态断言：再 tick 不重复下发。

边界：`test_offline_runtime_still_gets_no_config_push` —— `offline` Runtime 不产生 config 下发，
`desired/applied` 保持分离（不假装成功）。

### 3.3 回归前失败证据（证明用例有效）

在隔离 worktree 中把两处修复临时还原后运行：

```
FAILED tests/test_audit_aud004_005.py::test_degraded_runtime_receives_fix_and_converges_online
  AssertionError: 等待消息超时，已收到: ['WELCOME', 'ACK']   # 修复版本永不送达 = 死锁
FAILED tests/test_wecom_channel.py::test_empty_whitelist_fails_closed_with_honest_receipt
  AssertionError: assert 'replied' == 'rejected'           # 空白名单仍处理消息 = fail-open
2 failed
```

原始 JUnit：`docs/evidence/aud004_005/regression_before_fix.xml`

> **证据口径更正（2026-11-24，卡 `t_76f86906`）**：该回归前证据取自「共享工作树快照」，
> 快照里**同时含兄弟卡 AUD-001/003 的在途未提交改动**（`runtime/channels/wecom.py::approval_payload`
> 的 4 个新字段）。两条失败本身真实（审查 R1 已独立核实），但这份 XML **不能**当作
> 「只含本卡改动」的树证据；只含本卡改动的全量证据见 §4。

## 4. 全量 pytest

> **口径更正（2026-11-24，卡 `t_76f86906`）**：本节原稿写的是
> 「隔离 worktree（`HEAD cea4d88` + 本卡改动）→ 735 passed, 2 skipped, 0 failed」。该结论**不成立**：
> 那份 JUnit（`docs/evidence/aud004_005/full_suite_after_fix.xml`）把
> `test_approval_payload_exposes_control_plane_fields` 记为 passed，而 `3e35170` 的
> `approval_payload` 并没有 AUD-001/003 的 4 个字段 —— 只有**含兄弟卡在途未提交代码**的树才可能通过。
> 该文件保留作历史留档，**已被下面的新证据取代**（逐文件说明见 `docs/evidence/aud004_005/README.md`）。

下面全部在**干净 worktree**（`git checkout --detach <commit>`，`git status --porcelain` 为空，
树里没有任何在途未提交改动）里跑：

```bash
.venv/bin/python -m pytest -o addopts="" --junitxml=<file>
```

| 证据树（干净 detach） | 用例 | 结果 | JUnit |
|---|---|---|---|
| 基线 `4d80395`（本卡提交之前的 main） | 799 | **4 failed** / 793 passed / 2 skipped | `full_suite_baseline_4d80395.xml` |
| 本卡提交 `eb6e5c7`（main `7150494` + 本卡撤回断言） | 839 | **3 failed** / 834 passed / 2 skipped | `full_suite_after_fix_eb6e5c7.xml` |
| main tip `89e0465`（含本卡提交 `eb6e5c7`），全量 | 851 | **1 failed** / 848 passed / 2 skipped | `full_suite_after_fix_89e0465.xml` |
| main tip `1e4f48d`（= `89e0465` + 仅文档提交），**deselect 1 条他卡回归用例** | 851 | **0 failed** / 848 passed / 2 skipped / 1 deselected | `full_suite_0failed_1e4f48d.xml` |
| **本卡处置提交 `551795a`**（含撤回断言 + 本证据提交），**deselect 同一条他卡回归用例** | 869 | **0 failed** / 867 passed / 2 skipped / 1 deselected | `full_suite_0failed_551795a.xml` |

（文件均在 `docs/evidence/aud004_005/`；后两行的 deselect 命令都是
`--deselect tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`。
**验收口径取最后一行**：`551795a` 是本卡的处置提交（撤回断言 + 证据更正）。该树相对 `1e4f48d`
多出的提交**只有他卡 SEC-007（`b6d7cf3`）**，多出的 19 条用例全部来自
`tests/test_sec007_confirmation_gate.py`（全绿）。**RT-001（`8e522e0`，08:09）不在该树内**：
它落在 `551795a`（08:07）之后，`git merge-base --is-ancestor 8e522e0 551795a` = NO。
本卡的 0 failed 口径**只覆盖 `551795a`**，不随 main 后续推进而扩展：RT-001 落地后，tip `06cf0e8`
上 `console/api/routes/fleet.py` 引用了当时尚未提交的 `RuntimeFilterOptionsOut`
（`06cf0e8:console/api/schemas.py` 里没有该类），实测 `--collect-only` 为
`884 tests collected, 3 errors`（`tests/test_def006_004_test_terminal.py`、
`tests/test_def006r_rollback_operation.py`、`tests/test_info06_noop_rollback.py` 三个模块 collection error），
那时任何人跑全量都拿不到数字 —— 这属 RT-001 他卡范围（后由 CM-003 `5c079ee` 提交
`console/api/schemas.py` 解除，该树 `--collect-only` = 900 collected / 0 error）。
因此**不能**用「本提交之后的 docs-only 提交不改变测试结果」把本卡的 0 failed 类推到 tip；
tip 上若另有红点，归对应卡，不属本卡口径。）

结论：

- **本卡改动 0 新增失败**：基线 `4d80395` 是 4 failed，本卡提交后剩 3 failed（其中「契约副本」那条由兄弟卡
  `7150494` 修好），本卡**只动测试**、未改运行时行为。
- **残余的 1 条失败不是本卡的**：
  `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`
  —— 兄弟卡 `8e6a495`（AUD-001/003）把 `runtime/session_journal.py` 里「`failed` 回执只进 `receipts`、
  不进 `messages`」的分支连同 `append_session_receipt` 一起删掉了
  （`git diff 89e0465:runtime/session_journal.py 6f8f76b:runtime/session_journal.py` = 纯 **+46 行**），
  失败回执重新写进 `messages`，触发 BUG-R3-001 MINOR-01 的既有约束（失败尝试不得留下 user 轮）。
  逐提交实测（干净 detach）：`6f8f76b` 该用例 **1 passed** → `8e6a495` **1 failed**。
- 该失败**不能**用「恢复那 46 行」简单修掉：实测在 `89e0465` 上按 `6f8f76b` 恢复该文件后，
  上述用例转绿，但 `tests/test_aud007_approval_session_journal.py` 的
  `test_failure_notice_is_journaled_into_session` 与 `test_journal_records_every_terminal_status[failed]`
  转红（结果见 `docs/evidence/aud004_005/diagnostic_89e0465_plus_receipts_restore.xml`，2 failed / 847 passed）。
  即 AUD-001/003 的会话写入语义与 AUD-007 的用例期望之间**存在冲突**，需那两张卡统一口径，见 §7.4。
- 2 skipped = 项目级契约副本（`../../docs/contracts/openapi.json`）在 worktree 路径下不存在（既有边界，非本卡引入）。

## 5. 兼容性与影响面

- **语义变化（有意）**：`allowed_users` 为空/全空白 → 拒绝全部入站并回执。此前是放行所有人。
- **语义不变**：非空白名单的放行/拒绝、`allowed_groups` 空白语义、写审批、分段、去重、出站全部不变。
- **用例适配**：5 处（3 个文件）既有用例原先用 `allowed_users=[]` 作为「不限制」的便捷写法，现显式登记被测用户，
  断言语义未放宽（`3e35170` 的提交信息写成「4 处」，以本节为准，见 §7.3）：
  `tests/test_bug_r3_001_provider_failure.py` 的 `_config` 与 e2e 用例 settings、
  `tests/test_bug_r4_002_rejection_receipt.py` 的 `_config` 与 `_manager_config`、
  `tests/test_profile_injection.py` 的 Profile 注入 e2e settings。
- **运维提示**：已部署环境若有通道未配置白名单，升级后该通道会开始回执「通道未配置允许用户，请联系管理员」，
  属预期 fail-closed；在 Console 通道设置里登记允许用户即可恢复。

## 6. 并发协作说明（共享仓库）

本卡执行期间，同一工作树内另有卡片在改 `runtime/{service,flash_runner,mcp_client,runner_factory,tool_runtime,types,channels/runner_result}.py`、
`runtime/channels/wecom.py`（AUD-001/002/003 通道工具链路），其文件处于在途未提交状态。

- 本卡**只提交本卡路径**；`runtime/channels/wecom.py` 通过「HEAD + 本卡 hunk」单独立索引提交，
  未夹带他卡改动（提交后 `git show HEAD:runtime/channels/wecom.py` 不含他卡的 `ChannelRunContext` 等改动）。
- 全量 pytest 的「隔离 worktree」实际是共享工作树的**快照**（`cp -a` 级复制，含他卡在途未提交代码），
  并非「HEAD + 本卡改动」——这也是 §4 旧口径（735 passed / 0 failed）失效的原因，更正见 §4 与 §7。

## 7. 更正与勘误（2026-11-24，卡 `t_76f86906`）

审查 R1（`docs/code_review_report_aud004_005_r1.md`）BLOCKER-1 认定本卡提交 `3e35170` 夹带了
兄弟卡 AUD-001/003 的测试断言，导致 main 全量红。处置与更正如下。

### 7.1 撤回夹带断言（提交 `eb6e5c7`）

- `tests/test_wecom_channel.py::test_approval_payload_exposes_control_plane_fields`：
  删除 `approval_reason / risk_level / pending_tool_calls / tool_calls` 的 4 项存在性断言；
  DEF-015 的口径改为「13 个控制面判定字段**必须存在**」（子集断言）。
- 为什么不是「恢复 13 字段**全集**相等断言」：AUD-001/003 的实现（`8e6a495`）已并入 main，
  `approval_payload` 现在必然多出这 4 个字段，全集相等断言在 main 上**恒红**（实测 1 failed）。
  子集断言既守住 DEF-015 的控制面字段要求，又不替兄弟卡决定它自己的对外结构。
- 4 个新字段的断言落到 AUD-001/003 自己的用例文件，避免覆盖缺口：
  `tests/test_audit_tool_chain_approval.py::test_approval_payload_exposes_risk_level_and_pending_tools`
  （字段全集契约由该用例负责）。
- **历史未重写**：共享 main 上有多个卡并行提交，要让「断言随 `f9d4236` 一起提交」必须改写
  已发布的 main 历史（`git rebase`），会把其他卡的分支/在途工作一起打乱，风险远大于收益。
  因此断言归属用「移到 AUD-001/003 用例文件」等价落地；本提交**只动测试**，不改运行时行为。

### 7.2 证据口径更正

- §4 旧结论「隔离 worktree（HEAD cea4d88 + 本卡改动）→ 735 passed / 2 skipped / 0 failed」**不成立**。
  该 JUnit（`docs/evidence/aud004_005/full_suite_after_fix.xml`）把
  `test_approval_payload_exposes_control_plane_fields` 记为 passed，而 `3e35170` 的
  `approval_payload` 并没有这 4 个字段 —— 只有含兄弟卡在途代码的树才可能通过，
  即证据树并非「只含本卡改动」。该文件保留作历史留档，**已被 §4 的新证据取代**。
- §3.3 的回归前证据同样取自该快照（两条失败本身真实），口径已在该节更正。

### 7.3 提交信息「4 处」→ 实际 5 处

`3e35170` 的 message 写「既有用例适配：4 处 `allowed_users=[]` …」，实际改了 **5 处（3 个文件）**：

1. `tests/test_bug_r3_001_provider_failure.py::_config`（`allowed_users=[]` → `["ZhuJun"]`）
2. `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`（settings 补 `allowed_users`）
3. `tests/test_bug_r4_002_rejection_receipt.py::_config`
4. `tests/test_bug_r4_002_rejection_receipt.py::_manager_config`
5. `tests/test_profile_injection.py::test_channel_e2e_injects_profile_into_model_request`（settings 补 `allowed_users`）

提交信息无法改写（原因同上），以本节为准。

### 7.4 为什么不顺手修那条残余失败（范围纪律）

`tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`
的红是 `8e6a495`（AUD-001/003）引入的会话写入口径问题，本卡**不修**，理由：

1. 本卡明确要求「只改上述内容，不要顺带改其他行为」；改 `runtime/session_journal.py` 属于
   AUD-001/003 / AUD-007 的行为面。
2. `runtime/session_journal.py` 当前是**多人并行热点**：AUD-006/007 卡正在同一文件上工作
   （共享工作树里该文件已有未提交改动），本卡若提交自己的版本会直接冲掉它的在途工作。
3. 单行回滚已被证伪（§4 第三条）：恢复 46 行会让 AUD-007 的 2 条用例转红 —— 需要那两张卡先统一
   「失败回执进 `messages` 还是 `receipts`」的语义。

因此交付的是**失败中性**的本卡改动 + 归因证据，残余红点交由对应卡处置。
