# DEF-015 R1 MAJOR-01 修复聚焦复审报告（R2）

- **任务**：`t_5c317f8c`（backend_reviewer）
- **审查对象**：`backend/flash-agent-backend` HEAD `98b3014`（修复批 `ba93711` 代码+用例、`df6e357` 契约、`54ee94d` 日志证据、`98b3014` 修复方探针；**未 push**）
- **上游**：修复卡 `t_6d51fcb4`（backend_dev）；原报告 `docs/code_review_report_def015_r1.md`（approved=false，1 MAJOR）
- **审查方式**：只审查不修改（临时变异验证后逐字节还原，见 §5）
- **时间**：2026-11-21 18:39 UTC

---

## 一、结论

**approved = true**（0 BLOCKER / 0 MAJOR / 2 MINOR / 4 INFO / **security_issues = 0**）

- 原 **MAJOR-01 已闭环**：runner 抛异常与 `no_runner` 两条失败分支均**先释放领取权**（`claimed=false` 落盘）并把派生状态如实置为 `failed`；重试不再永久 409 `APPROVAL_IN_PROGRESS`，恢复后可执行且**业务写只发生一次**。
- **未引入双重执行**：原子 `claim` 语义未变，3 个并发批准仍只执行一次（实测）；失败后 2 个并发重试也只执行一次（实测）。
- **fail-closed 未弱化**：写任务仍先建审批、不预执行；非写任务仍直接执行。
- 原 32 项 Console 验收**无回归**（逐项复跑，唯一变化是 MINOR-01 让审计条数 7→8，属预期修复）。
- 契约 81 paths 不变，本人**自行重导出**后 4 份副本 sha256 完全一致（`4302bb1e…`）。
- 全量 pytest **一次**：609 tests / 0 failed / 0 errors / 1 skipped（exit=0）。
- 遗留 2 MINOR 均为**已声明的剩余风险/运维缺口**，不构成本次修复的回退，不阻塞放行（细则 §6）。

核销表见 §3，证据见 §7。

---

## 二、独立验证方法（不采信自报）

| # | 手段 | 说明 |
|---|---|---|
| 1 | **自建探针** `reviewer_r2/probe_r2.py` | 本人从零编写，真实 `runtime.service.create_app` → 真实 `_channel_command` 闭包 → 真实 `ChannelManager` → 真实 `WeComChannel`/`ApprovalStore`（真实 `wecom_approvals.json` 落盘、重载校验）。**26/26 PASS** |
| 2 | **R1 原探针原样复跑** | `reviewer_r1/probe_failpaths.py`、`reviewer_r1/probe_api.py` 未改一行，输出见 `probe_r1_*_after_fix_stdout.txt` |
| 3 | **原 32 项验收做「仪器化」复跑** | R1 脚本硬编码「审计 7 条」，因 MINOR-01 新增留痕变为 8 条 → 复制一份改为 8 条并打印逐条审计，**32/32 PASS**（`probe_r2_api_audit_instrumented*`） |
| 4 | **全量 pytest 一次** | `.venv/bin/python -m pytest -q --junitxml=…` → exit=0，junit `tests=609 failures=0 errors=0 skipped=1 time=446.6s` |
| 5 | **契约自行重导出** | `scripts/export_openapi.py` 两处各 81 paths，与已提交两副本 4 份 sha256 相同 |
| 6 | **变异验证 2 处** | 去掉异常分支 `release()`、去掉 `no_runner` 分支 `release()` → 对应用例均失败；`git checkout` 还原后 `runtime/channels/wecom.py` 与 HEAD 逐字节一致（sha256 `e5f5e04a…`） |

---

## 三、核销表

### 3.1 MAJOR-01（原阻塞项）

| 验收点（R1 要求） | 亲测结果 | 证据 |
|---|---|---|
| runner 抛异常后 `claim` 释放 | ✅ 存储 `{status: approved, executed: false, claimed: false, failed: true}` | probe A2 |
| `no_runner` 后 `claim` 释放 | ✅ 同上；`result.item.status=failed`，`error_code=APPROVAL_RUNNER_UNAVAILABLE` | probe B1/B2 |
| 状态如实（不谎报 `in_progress`/`approved`） | ✅ 派生 `failed`（列表 + approve 响应同源）；重试不再 `in_progress` | probe A4/A7/B4；原探针 B |
| 恢复入口行为正确（重试） | ✅ runner 恢复后重试 `executed`；**业务写仅 1 次**；重放 `already_executed` 不再执行 | probe A7/A8/A11 |
| 连续失败不永久卡死 | ✅ 3 次连续失败 `claimed=[False,False,False]`，第 4 次成功执行 | probe C1/C2 |
| 落盘可恢复（重启） | ✅ 失败后重载 `claimed=false/failed=true`；成功后重载 `executed=true/failed=false` | probe A5/A9/B3 |
| 成功后清失败标记 | ✅ `mark_executed` 清 `failed/failed_at/failed_error`，`executed` 优先 | probe A9/A10 |
| 不泄漏失败原因 | ✅ 对外 `approval_payload` 无 `failed_error` 字段 | probe A6 |

### 3.2 不引入双重执行 / fail-closed

| 验收点 | 亲测结果 | 证据 |
|---|---|---|
| 3 个并发批准只执行一次 | ✅ `statuses=[executed, in_progress, in_progress]`，`writes=1` | probe D1/D2 |
| **失败后** 2 个并发重试只执行一次 | ✅ `statuses=[executed, in_progress]`，`writes=1` | probe E2 |
| `claim()` 语义未变（仍拦 `executed`/`claimed`） | ✅ 代码核对 + 并发实测 | `wecom.py:273-285` |
| fail-closed 未弱化 | ✅ 写任务 `approval_required` 且 runner 未被调用；非写任务直接 `replied` | probe G1/G2 |
| 失败后不可被「拒绝」洗白 | ✅ `failed` 项再拒绝 → `already_decided` + item 仍 `failed`，且仍可再批准 | probe F1/F2 |

### 3.3 同批 MINOR

| 编号 | 修复点 | 亲测结果 |
|---|---|---|
| MINOR-01 | 未映射错误码 `raise` 前统一记 failure 审计 | ✅ 未映射 `CHANNEL_RUNTIME_OFFLINE`（原不记）现落审计；8 条 `channel.approve` 审计（3 success / 5 failure）全部含 `channel_id`+`approval_id`；`detail.error_code` 正确 |
| MINOR-03 | 删除死代码 `target_hint` | ✅ 全仓库无残留引用，`resources.py` 末尾重复函数已删 |
| MINOR-04 | 空白 `approval_id` → 400 | ✅ `field_validator` strip 后非空并返回 strip 值；Runtime 侧 `APPROVAL_ID_REQUIRED` 兜底仍在（纵深防御） |
| INFO-02 | `ChannelApprovalOut.status` 收紧为 Literal | ✅ 契约 `enum` 含 `failed`；`ApprovalState` 与 Runtime `APPROVAL_STATES` 同源 |

### 3.4 原 32 项 Console 验收回归

仪器化复跑 **32/32 PASS**，抽查关键项实测：

- 未认证 401 / viewer 只读 / viewer 决策 403 / 无 CSRF 403 且未执行；
- 批准 `executed` 且 runner **+1**；重复批准 `already_executed` 且 **+0**；已执行/已拒绝再决策 409 `ALREADY_DECIDED`；
- 未知 id、跨通道 id 404（不越权）；Runtime 离线 503 未执行；`decided_by` 取登录用户（body 冒名被忽略）；
- `status` 过滤/分页/非法 status 400；`write_approval_required=false` 行为不变；落盘与内存一致。

唯一「变化」：审计条数 7→8（第 8 条为 `CHANNEL_RUNTIME_OFFLINE`，即 MINOR-01 的预期效果），R1 脚本硬编码 7 因此报 1 项 FAIL——**属断言陈旧，非回归**（见 §6 INFO-03）。

---

## 四、契约核对（自行重导出）

```
.venv/bin/python scripts/export_openapi.py \
  --output <scratch>/openapi_r2_project.json --repo-output <scratch>/openapi_r2_repo.json
→ 两处各 81 paths
4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc  （本人重导出 · 项目级）
4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc  （本人重导出 · 仓库输出）
4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc  （/opt/.../docs/contracts/openapi.json）
4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc  （仓库 docs/contracts/openapi.json）
```

契约 diff 范围仅限：`ChannelApprovalOut.status` 描述 + `enum`（含 `failed`）、`GET approvals` 的 Query `pattern`/描述/summary、`POST approve` 描述（失败可重试语义）。无越界改动，81 paths 不变。前端 UI 需按 `no_runner`/`failed` 展示（已在前端卡 `t_0e016c61` 的核对点中）。

---

## 五、变异验证（独立 2 处）

| 变异 | 结果 |
|---|---|
| 删除异常分支 `self.approvals.release(...)` | ❌ `test_runner_exception_releases_claim_and_retry_executes_once` FAIL（`assert (True is False)`，第 481 行 claimed 仍 True） |
| 删除 `no_runner` 分支 `release()` | ❌ `test_no_runner_releases_claim_so_approval_is_retryable` FAIL |

还原后 `git status` 仅剩未跟踪的 `docs/evidence/def015/reviewer_r2/`；`runtime/channels/wecom.py` sha256 与 `git show HEAD:` 一致（`e5f5e04a…`），未改动产品代码。

---

## 六、新发现问题分级（均不阻塞）

### MINOR

**MINOR-01（r2）重试可能重复一次业务写（跨尝试 at-most-once 不保证）**

- 位置：`runtime/channels/wecom.py:545-551`（异常分支 `release`）
- 事实：本次修复把「永久卡死」换成「可重试」。并发层 at-most-once 已实测保持；但若 runner 在**业务写已落地之后**才抛错/被取消（超时、Runtime 停机），操作人再批准会再执行一次业务写。
- 影响：极端场景下可能重复创建/重复删除任务。修复方已在 `docs/fix_log_backend_def015_r1_20261121.md §6` 据实披露，且重试是**人工显式动作**（列表明确显示 `failed`）。
- 建议：后续在 agent 写路径引入幂等键（approval_id → 业务操作 request id），或给「失败后重试」加显式 `force=true` 语义；不建议因此回退本次修复（回退等于永远丢失该写）。

**MINOR-02（r2）`claimed=true` 残留无控制面恢复入口**

- 覆盖两类：Runtime 崩溃/被 kill 在执行中途（`claimed=true` 已落盘）；升级前被 R1 缺陷卡死的历史项。
- 现状：本次按 fail-closed **刻意不自动回收**（无法判断业务写是否落地，自动释放等于引入重复执行），修复方 §6 已建议后续加「控制面人工释放（reset）」。
- 建议：新增需 `channels:write` + CSRF + 审计的 `POST /channels/{id}/approvals/{approval_id}/release`（或 startup 巡检 + 人工确认），并给运维手册补一条排障路径。属独立小卡，不影响本卡放行。

### INFO

| 编号 | 说明 |
|---|---|
| INFO-01（r2） | `release()` 内部 `_persist()` 若抛 I/O 异常，会**掩盖原始 runner 异常**（内存字段已改、磁盘可能仍 `claimed=true`）。建议 `try: release() except: log` 后再 `raise` 原异常；仅在磁盘故障时可达，影响面极小 |
| INFO-02（r2） | 重试执行成功后，存储里的 `decided_by` 仍是**首次**批准人；「谁触发了第二次执行」只留在审计里。建议后续给 store 增加 `attempts/failed_by`，便于追责 |
| INFO-03（r2） | R1 证据脚本 `probe_api.py` 硬编码「审计 7 条」，本次 MINOR-01 使其恒报 1 项 FAIL（实测 8 条）。建议把该断言改为 `>=7` 或 8 条并注明新增来源，避免后续复审误判为回归 |
| INFO-04（r2） | `ChannelApproveOut.status` 仍是自由字符串（INFO-02 只收紧了 `ChannelApprovalOut`）。当前取值集合（executed/rejected/already_executed/already_decided/in_progress）稳定，可顺手收紧为 Literal |

---

## 七、安全审查（security_issues = 0）

- 权限：`POST approve` 仍 `require_global(CHANNELS_WRITE)`，`require_global` 在 `try` 之前，未映射错误码的审计**不会**为越权请求留痕；`decided_by` 仍只取登录用户（实测冒名被忽略）。
- CSRF/Origin：中间件未改；实测无 token → 403 `CSRF_INVALID` 且 runner 未调用。
- 敏感信息：`failed_error` 仅落盘（值仅异常类名/`runner_unavailable`），不进对外 payload、不进审计 detail；审计 detail 仅 `channel_id/approval_id/approved/error_code/decided_by`，无新 PII。
- 无 SQL/命令注入面变化；`approval_id` 仍经 schema 校验（strip 后非空、1~64）+ Runtime `APPROVAL_ID_REQUIRED` 双保险；未引入 `eval`/路径拼接/反序列化。
- 审计量：离线尝试现在也留痕（每条一次 `db.commit`），仅授权用户可达此路径，无放大攻击面。

---

## 八、证据清单（`backend/flash-agent-backend/docs/evidence/def015/reviewer_r2/`）

| 文件 | 内容 |
|---|---|
| `probe_r2.py` / `probe_r2_stdout.txt` | 自建探针源码 + 26/26 PASS（A–G 七组） |
| `probe_r1_api_after_fix_stdout.txt` | R1 原 32 项脚本原样复跑（31 PASS / 1 陈旧断言） |
| `probe_r2_api_audit_instrumented.py` / `_stdout.txt` | 仪器化 32/32 PASS + 8 条审计逐条明细（第 8 条 `CHANNEL_RUNTIME_OFFLINE`） |
| `probe_r1_failpaths_after_fix_stdout.txt` | R1 失败路径脚本原样复跑：`claimed=True→False`、`approved→failed`、重试不再 `in_progress` |
| `pytest_r2_full.log` / `pytest_r2_full.xml` | 全量一次：`tests=609 failures=0 errors=0 skipped=1`，exit=0，446.6s |
| `openapi_r2_project.json` / `openapi_r2_repo.json` | 本人重导出两副本（各 81 paths，sha256 `4302bb1e…`） |
| `mutation_check_1_runner_release_removed.log` | 变异 1 被捕获 |
| `mutation_check_2_no_runner_release_removed.log` | 变异 2 被捕获 |

复核命令（供下轮直接复用）：

```bash
cd backend/flash-agent-backend
.venv/bin/python docs/evidence/def015/reviewer_r2/probe_r2.py
.venv/bin/python docs/evidence/def015/reviewer_r2/probe_r2_api_audit_instrumented.py
.venv/bin/python -m pytest -q --junitxml=/tmp/r2.xml
```

---

## 九、结论与后续

- **MAJOR-01 闭环**，原 32 项验收无回归，契约一致，全量测试绿，安全无新增问题 → **approved = true**。
- 建议开后续卡（不影响本卡）：
  1. Runtime：`claimed=true` 残留的**控制面人工释放**入口 + 运维手册排障（MINOR-02 r2）；
  2. Runtime/Agent：写路径**幂等键**，消除「失败后重试」重复写窗口（MINOR-01 r2）；
  3. 证据维护：把 R1 `probe_api.py` 审计断言更新为 8 条（INFO-03 r2）。
- 前端卡 `t_0e016c61` 可依最终契约开工：`status` 新增 `failed`，`POST approve` 失败后**可再次批准**（`503 APPROVAL_RUNNER_UNAVAILABLE` 由「假可重试」变「真可重试」），409 `APPROVAL_IN_PROGRESS` 仅表示确实有执行在进行。
