# 修复日志：AUD-004/005 审查 R1（BLOCKER + MAJOR + MINOR）— 2026-11-24

- 修复卡：`t_42fc7ddb`（后端 / 安全批必修）
- 审查报告：`docs/code_review_report_aud004_005_r1.md`（`t_6b4f52c8`，approved=false）
- 被审实现：`3e35170`（AUD-004 fail-closed + AUD-005 degraded 自愈）
- 需求条款：`FlashAgent_Requirements_v1.0` §6.4「Channel / allow_from：**禁止默认任意用户**」；
  §7 配置中心「坏配置不得让设备永久卡死」（自愈不得以无界重推为代价）
- 工作目录：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 分支：`t_42fc7ddb`（基于 main `5c079ee`，隔离 worktree；共享工作树当时有他卡未提交改动，
  因此本卡**不在共享树提交**，避免把别人的 `git add` 状态夹带进来）

## 0. 处置一览

| 编号 | 级别 | 结论 | 代码位置 |
|---|---|---|---|
| BLOCKER-1 | BLOCKER | **已在 `eb6e5c7` 处置完毕**，本卡复核当前 HEAD 该断言合法、不再夹带 | `tests/test_wecom_channel.py`、`tests/test_audit_tool_chain_approval.py` |
| MAJOR-1 | MAJOR | 修：按 `(runtime, desired_version)` 记失败次数 → 指数退避 + 上限 + 耗尽明确失败态 + 审计告警；新版本发布重置计数 | `config_service.py`、`control/plane.py`、`control/handlers.py`、`config.py`、迁移 `0009` |
| MINOR-1 | MINOR | 修：空白名单时**群聊不投递回执**（群/@ 门禁同样约束回执面），私聊保持如实回执 | `runtime/channels/wecom.py` |
| MINOR-2 | MINOR | 修：`mark_applied` 不再无条件置 `online`；心跳组件异常时保持 degraded，收敛 online 只由心跳负责（组件健康落库） | `config_service.py`、`runtime_service.py`、`db/models.py`、迁移 `0009` |
| MINOR-3 | MINOR | 修：去重标记移到**鉴权通过之后**（被拒消息不消费 `msg_id`） | `runtime/channels/wecom.py` |
| （顺带） | — | 修 main 断链：`channel.enabled` 属性不存在 → `/channels/{id}/connect|test|send` 500（**独立 commit**，非本卡缺陷，见 §5） | `console/api/routes/resources.py` |

MINOR-4（修复日志/证据口径）以本日志重述；MINOR-5（关键失败路径无用例）由
`tests/test_aud004_005_review_r1_fixes.py` 补上（`CONFIG_FAILED` / 退避 / 上限 / 换版本恢复）。

## 1. BLOCKER-1：夹带他卡断言（已由 `eb6e5c7` 处置）

**复核结论：当前 HEAD 上该断言合法，无需再改。**

- `3e35170` 在 `tests/test_wecom_channel.py` 追加了 `approval_reason/risk_level/
  pending_tool_calls/tool_calls` 四个字段的**全集相等**断言，而当时实现里没有 → main 红。
- `eb6e5c7`（`t_76f86906`）做了正确的归属处置：`test_wecom_channel.py::test_approval_payload_
  exposes_control_plane_fields` 回到「控制面判定所需 13 字段 **子集**」口径，字段全集契约
  移到 AUD-001/003 自己的用例 `tests/test_audit_tool_chain_approval.py::test_approval_payload_
  exposes_risk_level_and_pending_tools`。
- 通道工具链批（`8e6a495`/`f9d4236`）已把实现补齐（`runtime/channels/wecom.py::approval_payload`
  里 `approval_reason` / `risk_level` / `pending_tool_calls` / `tool_calls` 均在），本卡在当前
  HEAD 全量跑通这两条用例（§6 证据）。**本卡未新增任何他卡断言，也未改这两条用例的语义。**

## 2. MAJOR-1：`CONFIG_FAILED` → 无退避、无上限重推

### 2.1 缺陷链路（审查实测：3 tick = 3 次下发）

```
CONFIG_DESIRED → 设备 ACK(applying) → CONFIG_FAILED → mark_failed(status=degraded, assignment=failed)
→ 下一个 tick 立刻再次收集（只跳过 applying，不跳过 failed、也没有失败计数）
→ 重推同一版本 → 再失败 ……（每轮 mark_failed + audit(config.apply.failed)，审计表 append-only）
```

### 2.2 修复

**账本落库**（迁移 `0010_config_apply_retry`，只加列；合并验证时因与 CM-003 R1 的
`0009_runtime_tag_lower_index` 撞号，由 `0009` 重编号而来）：

| 列 | 语义 |
|---|---|
| `fa_config_assignments.apply_attempts` | **针对当前期望版本**已确认的应用失败次数 |
| `fa_config_assignments.apply_attempts_version_id` | 该计数归属的期望版本（≠ 当前期望版本 ⇒ 视为 0 次） |

**策略**（`console/config.py`，均可配）：

| 设置 | 默认 | 含义 |
|---|---|---|
| `control_config_max_apply_attempts` | 3 | 同一期望版本最多允许的失败次数，达到即停止自动重推 |
| `control_config_retry_base_seconds` | 2.0 | 第 1 次失败后的等待 |
| `control_config_retry_backoff_factor` | 2.0 | 指数倍率（第 n 次失败等 `base × factor^(n-1)`） |
| `control_config_retry_max_seconds` | 60.0 | 单次等待封顶 |

**写入侧**（`config_service.mark_failed`）：同版本失败次数 +1、`last_reconciled_at` 记本次失败时刻
（退避起点）、`reconcile_status` 保持 `failed`。

**判定侧**（`config_service.apply_retry_skip` ← `plane._collect_config_pushes`）：
仍在退避窗口 → 跳过本轮（INFO 日志）；达到上限 → **永久跳过同一版本**（DEBUG 日志，不产生审计行）。

**耗尽语义**（`handlers._handle_config_failed`）：`attempts == max` 时
- `last_error_code = APPLY_RETRY_EXHAUSTED(<原错误码>)`（明确失败态，控制台/对账页可见）；
- `record_audit("config.apply.retry_exhausted", outcome=failure, detail={attempts,max,error_code,note})`
  + `logger.error` 告警（**只落一次**）；
- ACK 回包带 `attempts / max_attempts / retry_exhausted`，设备侧可观测。

**重置侧**：`publish_version` / `set_desired`（含 rollback / reapply）与 `mark_applied` 都
`reset_apply_attempts()` —— 新期望版本重新获得完整重试预算，自愈路径不被旧版本失败史卡死。

**复位审计增长**：修复前 3 tick = 3 行 `config.apply.failed`（无上限）；修复后同一版本最多
`max_apply_attempts` 行 + 1 行 `retry_exhausted`，之后归零增长。

### 2.3 效果断言（`tests/test_aud004_005_review_r1_fixes.py::test_config_failed_retries_backoff_then_exhaust_and_reset`）

真实控制面链路（真实 DB/Envelope/Hub+ControlPlane+handlers，只换进程内 FakeWebSocket），
时间用**可控时钟**推进（`console.control.plane._now`），不 sleep 赌时序：

1. 设备连发 `CONFIG_FAILED` → 退避窗口内连续 **3 个 tick 0 次下发**（旧实现此处 3 次）；
2. 窗口 0.5× 时仍被挡，1.2× 时允许第 2 次尝试；
3. 第 2 次失败后窗口翻倍（`base×factor`）：**1.2×base 时仍被挡**，2.4×base 才放行
   → 断言的是「间隔指数增长」而非固定间隔；
4. 第 3 次失败 = 上限 → `last_error_code` 以 `APPLY_RETRY_EXHAUSTED` 开头、`reconcile_status=failed`、
   `config.apply.retry_exhausted` 审计 1 条、`config.apply.failed` 审计恰好 3 条；
5. 退避窗口早已过期（时钟 +30s）也不再下发 → 上限是硬约束；
6. 发布人工修复版 → 计数归零 → 正常下发 → 双阶段应用后 `online / in_sync`。

## 3. 同批 MINOR（安全相邻）

### 3.1 MINOR-1：空白名单回执绕过群/@ 门禁

- 缺陷：`_allowed()` 先判白名单，群/@ 判定在其后 ⇒ 空白名单期间，机器人在**所有群**里对
  **每条消息**（含未 @ 的）回一条「通道未配置允许用户」。
- 修复：抽出 `_group_gate_reason()`（与 `_allowed` 群聊分支同口径）；`handle()` 的
  `ALLOWED_USERS_UNCONFIGURED` 分支对 `chat_type == "group"` **静默忽略**（`status=ignored`，
  无回执），并把门禁原因（`GROUP_NOT_ALLOWED` / `MENTION_REQUIRED`）如实落日志与 `reason`；
  **私聊保持如实回执**（配置缺失必须让用户知道，不能静默丢弃）。
- 断言：`test_empty_whitelist_group_message_gets_no_receipt`（@ 且群允许 / 群不允许 / 未 @ / 私聊 4 例）。

### 3.2 MINOR-2：`mark_applied` 假 online 窗口

- 缺陷：`mark_applied` 无条件 `runtime.status = "online"`。AUD-005 让 degraded 也能收配置后，
  因**组件异常** degraded 的 Runtime 一应用任意配置就显示 online，直到下一次心跳（15s）才回
  degraded —— 控制台/告警出现最长一个心跳周期的假 online，与 N-11「组件异常不推进 last_good」口径不一致。
- 修复：心跳把上报的 `components` 落库（迁移 `0009`：`fa_runtimes.health_components_json`），
  `mark_applied` 按**最近一次心跳的组件健康**复算：组件仍异常 → 保持 degraded；组件健康 →
  正常收敛 online（例如配置失败导致的 degraded，应用修复版即可收敛）。
  组件健康的唯一权威来源仍是心跳（`runtime_service.record_heartbeat`）。
- 断言：`test_component_degraded_is_not_masked_by_mark_applied`（心跳 channels=error → degraded →
  应用新版本后**仍 degraded** → 健康心跳才 online）；原 AUD-005 用例
  `test_degraded_runtime_receives_fix_and_converges_online` 同步更正为「应用后保持 degraded +
  健康心跳收敛 online」（该用例原先断言的正是被审查判定为缺陷的行为）。

### 3.3 MINOR-3：去重先于鉴权

- 缺陷：`handle()` 在 `_allowed()` 之前 `dedupe.mark(msg_id)` ⇒ 被拒消息的 `msg_id` 已被消费；
  管理员补上白名单后网关按同一 `msg_id` 重投会被判 `duplicate` 且无任何回执（用户以为消息丢了）。
- 修复：`seen()` 仍在最前（幂等护栏），`mark()` 移到**鉴权通过之后**。
- 断言：`test_rejected_message_is_not_dedupe_marked`（被拒 → 补白名单 → 同 `msg_id` 重投被正常处理；
  通过鉴权后的重复投递仍然 `duplicate`）。

## 4. 兼容性与影响面

- 未改任何既有 API 契约字段；`reconcile_view` 仅**多余**键（`apply_attempts`/
  `apply_attempts_version_id`），`ConfigReconcileOut` 默认忽略额外键，OpenAPI 不变。
- 迁移 `0009` 只加列 + `PRAGMA user_version = 9`，不重写既有行；`health_components_json`
  默认 `'{}'`（无组件异常记录）⇒ 升级后旧的「degraded → 应用配置 → online」行为对
  非组件故障原因仍成立。
- 被改语义只有两处，均为审查明确要求：空白名单群聊不回执；组件异常时应用配置不抹平 degraded。

## 5. 顺带修复 main 断链（独立 commit，非本卡缺陷）

`8e522e0`（SEC-005 审计 before/after）在 `console/api/routes/resources.py` 里写了
`channel.enabled`，但 `Channel` 模型没有该属性（启用标记在 `settings_json` 里）⇒
`/channels/{id}/connect`、`/test`、`/send` 三个端点在写审计时 `AttributeError` → 500。
这是 **main 上的既有断链**（`git log -S "channel.enabled"` 唯一来源 `8e522e0`），不在审查报告
范围内，但会让任何卡在干净树跑全量都看到红。本卡以**独立 commit**修复（`_channel_enabled_state`
读 `settings_json.enabled`，缺省视为启用），便于单独审阅/回滚，不与他卡实现混在一起。

> 归属声明：该段代码属 SEC-005 审计卡，本卡只做**最小止血**（不改审计语义、不改契约）；
> 若 SEC-005 后续要调整审计字段命名，请以那个卡为准。

## 6. 全量测试证据

证据目录：`docs/evidence/aud004_005_r1/`（`README.md` 有完整口径与失败归属）。

- **干净基线**（`git worktree add --detach … 21bf326`，不含本卡改动）：**16 failed / 882 passed / 2 skipped**
  （900 collected，709.71s）→ `full_suite_baseline_21bf326.xml`。
- **本卡分支全量**：**16 failed / 886 passed / 2 skipped**（727.99s）→ `full_suite_after_fix.xml`。
  其中 15 条为基线继承的 **RT-001 回归**（`8e522e0` 的启动 Schema 校验拒绝 `runner.mode='flash'`
  → `/v1/execute` 503，fr012/fr013/m08_m11/bug_r3_001 全是其下游）；1 条是本卡新增迁移把
  `user_version` 8→9 后 `test_console_api.py` 的硬编码断言未同步（**已在本卡内修好并复跑通过**）。
- **定向复跑**（6 个文件，含本卡全部修复面 + 迁移同步）：**90 passed** → `targeted_after_fix.log`。
- 失败集差集：`after − baseline` = ∅（除上述已修的那一条）；基线中
  `test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime` 已由本卡止血变绿。

> 说明：本卡交付时 **main/基线本身是红的（16 条，RT-001 回归）**，因此「全量 pytest 绿」在
> 不带他卡修复的前提下不可达。本卡的验收口径取「**无新增失败 + 本卡修复面全绿 + 已止血一条**」，
> 基线红已作为独立跟进卡交给 lead（见 `kanban` 卡片 `[跟进] main 全量红：RT-001 runner.mode 与启动 Schema 冲突`）。

## 7. 合并验证（收尾卡 `t_287a83e8`，2026-11-24）

### 7.1 前置：RT-001 夹具修复已入 main（按内容核对，不按 sha）

main 树上逐项核实（lead 已确认 `052d17d` 被并行卡 amend 成 `bec7a2c`，故按内容判定；
在 `9b8339e` 与终态 `fb78fb8` 上内容一致）：

| 项 | main 实际内容 | 结论 |
|---|---|---|
| fr012 夹具 | `tests/test_fr012_no_duplicate_write.py:107,190` → `"mode": "fast_tool"` | ✓ |
| fr013 夹具 | `tests/test_fr013_dry_run_compare.py:162,226,284,310,351` → `fast_tool` | ✓ |
| bug_r3_001 夹具 | `:53,428,446` → `fast_tool`，且 `:428` 带 `schema_version` | ✓ |
| runner.mode 契约 | `shared/protocols/config_schema.py:13` `EXECUTION_MODES = ("direct", "fast_tool", "complex")` —— **未被放宽成含 `flash`** | ✓ |
| 死默认改名 | `console/config.py:56-57` `runner_engine`（含旧名注释） | ✓ |
| 通道审计止血 | `resources.py` connect/test/send `before` 为 `channel.channel_type` | ✓ |

### 7.2 rebase 与冲突处置（保双方）

收尾期间 main 仍在前进：本卡先 rebase 到 `9b8339e` 取证，终态再 rebase 到 **`fb78fb8`**
（`3cc48bc` SEC-007 证据 / `aad5e12` CM-003 R1 必修 / `fb78fb8` CM-003 证据）。终态提交：
`b721bd1` → **`df1406c`**、`921383e` → **`cd3d5dd`**，其后两笔收尾补充 **`7a79085`**（契约重生成）、
**`c67f9bb`→本提交**（本日志 + §7 证据；sha 随 amend 变化，以分支 tip 为准）。

三处冲突，两类处置：

**(a) `console/api/routes/resources.py`（hotspot）：保双方。** main `bec7a2c` 的
`before={"connected": False, "channel_type": ...}` 与分支 `_channel_enabled_state()` 修的是
同一个 500 根因（`Channel` 无 `enabled` 物理列），合并后 `before` 同时带身份字段与启用态：

```python
before={"connected": False, "channel_type": channel.channel_type,
        "enabled": _channel_enabled_state(channel)},
```

（`test`/`send` 同形。）未删任何一方语义；`test_sec005_audit_before_after.py` 前后态语义
断言 **4 passed**。

**(b) 迁移撞号：`0009_config_apply_retry` vs main CM-003 R1 的 `0009_runtime_tag_lower_index`**
（两者 `down_revision` 都是 `0008_runtime_tags` ⇒ 双 head，`upgrade head` 会直接报 Multiple
heads）。按到达顺序把本卡迁移重编号为 **`0010_config_apply_retry`**：
`down_revision = "0009_runtime_tag_lower_index"`、`PRAGMA user_version` 9→10（降级回 9），
DDL 内容一字未改；`tests/test_console_api.py`、`tests/test_db_schema.py` 的 head 版本断言与
迁移链注释同步 9→10，并保留本卡新增列/索引断言（`alembic heads` 实测单 head =
`0010_config_apply_retry`）。

### 7.3 全量结果（0 failed）

隔离 worktree `wt-fe287` @ 分支 tip（`36c9753`），`PYTHONPATH=$PWD` + 主仓 `.venv` 解释器、
`-o addopts=""`、重定向只读 tail：

- **974 例：972 passed / 2 skipped / 0 failed**（419.93s）→ `merge_verification_suite.xml`

（中间态 rebase 到 `9b8339e` 时另跑过一次 959 例 / 957 passed / 2 skipped / 0 failed，结论一致；
终态数字以本节为准。2 skip 为项目级契约副本参数在隔离 worktree 下不存在时的既有 skip。）

**15 条 RT-001 继承红逐条核销**（基线 `full_suite_baseline_21bf326.xml` 的失败集 → 终态结果，
逐条 `passed`，机器对照见 `merge_verification_reconcile.log`）：

| # | 用例 | 终态 |
|---|---|---|
| 1-4 | `test_fr012_no_duplicate_write.py`（4 条） | passed ×4 |
| 5-8 | `test_fr013_dry_run_compare.py`（4 条） | passed ×4 |
| 9 | `test_m08_m11_contract.py::test_operations_list_and_audit_dto` | passed |
| 10 | `test_bug_r3_001_provider_failure.py::test_legacy_duplicate_user_turn_is_merged_on_retry` | passed |
| 11-15 | `test_rt001_startup_schema.py`（缺 base_url / 缺 runner 段 / 非整型 max_model_calls / 缺 schema_version / last_good 回退） | passed ×5 |

基线第 16 条 `test_wecom_runtime_wiring.py::test_console_channel_commands_dispatch_to_runtime`
（本分支 `channel.enabled` 止血面）同样 **passed**。基线失败集 16 条 → 0 条，无新增失败
（基线 900 例 → 终态 974 例，差额 = main 新增用例（CM-003/SEC-007 等）+ 本分支
`test_aud004_005_review_r1_fixes.py`）。

### 7.4 合并前发现并补齐：main 漏导出的契约路径（非本分支缺陷）

`test_openapi_contract_sync[<repo>/docs/contracts/openapi.json]` 红：`仅 app 有=
['/api/v1/runtimes/self/provider-secrets:resolve']`。归因：该路由由 **main `a951a0e`
（`t_23ff5633`，DEF-PV001-01）** 加入 `console/api/routes/runtime_self.py:128`，但该卡未重跑导出；
在 **main `9b8339e` 干净树上同样复现**（`wt-main9b` 基线实测 failed），非本分支引入。

处置：按用例提示重跑 `scripts/export_openapi.py` 重生成仓库副本，diff = **+71 / −0**，内容仅为该
路径与其 `ProviderSecretResolveIn` schema（纯生成产物，无本卡业务语义；独立 commit `7a79085`
便于归属/回滚）。rebase 到 `fb78fb8` 后复验：契约与 live app spec **全等**（`test_openapi_contract_sync`
仓库副本参数 passed，CM-003 新增路由无遗漏）。未改业务代码、未放宽任何契约 enum。

### 7.5 已知 flake（非本卡面，已留证）

首次全量（rebase 到 `9b8339e`）时
`test_fr012_no_duplicate_write.py::test_crash_mid_write_does_not_duplicate_on_restart` 红
（`RuntimeError: runtime 子进程启动即退出`，子进程 stderr 被用例丢弃）。归因证据：

- 同一用例**孤立连跑 3 次全 passed**（本分支），main 基线孤立连跑 2 次全 passed；
- 与 `test_openapi_contract_sync.py` 同会话成对跑也 passed；
- 用探针复刻同一子进程启动（捕获 stderr）**始终 STILL RUNNING**，即不是配置/Schema 问题；
- 其后两次全量（`9b8339e` 复跑 + `fb78fb8` 终态 §7.3）该用例均 passed。

结论：并行卡高负载下的子进程启动抖动（机器同时跑多卡 pytest），非本分支引入，也非 RT-001 面。

