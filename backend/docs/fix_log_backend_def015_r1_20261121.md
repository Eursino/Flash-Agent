# DEF-015 R1 复审修复日志：审批执行失败路径释放领取权 + 状态如实（MAJOR-01）

- **任务**：`t_6d51fcb4`（backend_dev）
- **来源**：DEF-015 快审 R1 `t_7d293b24`，报告 `docs/code_review_report_def015_r1.md`
- **缺陷**：R1 MAJOR-01（`runtime/channels/wecom.py:462-508`，审批失败路径永久卡死 + 状态误报）
  同批处理 MINOR-01 / MINOR-03 / MINOR-04
- **仓库**：`backend/flash-agent-backend`（修复前 HEAD `66aa936`；本地 commit `ba93711` +
  契约 `df6e357`，**未 push**）
- **部署影响**：未改 compose / 镜像 / 容器；前端 UI 需按 `status=failed` 增加展示（后续卡）

---

## 1. 缺陷回顾（根因）

`WeComChannel.approve()` 先 `ApprovalStore.claim()`（同步原子领取，`claimed=true` 落盘）再调
runner，失败分支不回滚：

1. runner 抛异常 → 异常冒泡 → Runtime NACK → Console 502 `COMMAND_REJECTED`，`claimed` 不释放；
2. `no_runner` → 返回 `APPROVAL_RUNNER_UNAVAILABLE`（Console 503，语义上暗示可重试），同样不释放；
3. 之后任何重试：`decide()` 对非 `pending` 无效 → `claim()` 返回 False → 派生状态只看
   `status=="approved" and not executed` → 判为 `in_progress` → **永久 409**。

后果：一次瞬时 runner 故障即让该写任务**永久不可执行**（业务写丢失），列表却仍显示
`approved`（既非执行也非拒绝），控制面无重试/释放入口，只能手工改 `wecom_approvals.json`。
审查方探针证据：`docs/evidence/def015/reviewer_r1/probe_failpaths_stdout.txt`。

## 2. 修复内容

### 2.1 `ApprovalStore.release()`（失败即释放领取权）

`runtime/channels/wecom.py`

- 新增 `release(approval_id, *, error="")`：`claimed=false`、`claimed_at=None`、`failed=True`、
  `failed_at=<now>`、`failed_error=<原因>` 一并**落盘**；
- 已 `executed` 的项直接返回、不被失败路径覆盖（成功执行是终态）；
- `create()` 新增 `failed/failed_at/failed_error` 初值；`mark_executed()` 成功时清除失败标记
  （`failed` 只描述「最近一次执行尝试失败」）；
- `claim()` 语义未变（仍同步原子、只拦 `executed`/`claimed`）——失败后存储状态仍是
  `approved`，因此**释放后 claim 可再次成功**，无需额外迁移。

### 2.2 派生状态新增 `failed`（如实呈现）

- `APPROVAL_STATES = (pending, approved, rejected, executed, failed)`；
- `approval_state()` 优先级：`executed` > `failed` > 存储状态（存储里已执行项仍记
  `approved`，失败项也仍记 `approved`，因此必须由标记派生，不能直接回读存储状态）；
- `approval_payload()`：**对外字段集不变**（不扩张契约面），`status` 取值扩展为五种，
  列表与 `approve` 响应同源呈现；`failed` 不暴露内部原因（原因留 `failed_error`，仅落盘）；
- Console 契约同步：
  - `console/api/schemas.py`：`ApprovalState = Literal[pending|approved|rejected|executed|failed]`，
    `ChannelApprovalOut.status` 收紧为该 Literal（顺带核销 INFO-02），描述更新；
  - `console/api/routes/resources.py`：`GET /channels/{id}/approvals` 的 `status` Query
    pattern 加 `failed`，summary/description 同步；
  - 契约重导出后 81 paths 不变，两副本逐字节一致（见 §4）。

### 2.3 `approve()` 两条失败分支均先释放再报错

```python
callback = runner or self.runner
if callback is None:
    # runner 不可用不是「执行中」
    released = self.approvals.release(approval_id, error="runner_unavailable")
    return {"status": "no_runner", ..., "item": approval_payload(released)}
try:
    result = callback(...)          # 同步或 await
except BaseException as exc:        # 含 CancelledError（Runtime 超时/停机取消）
    self.approvals.release(approval_id, error=f"runner_{type(exc).__name__}")
    raise
```

- **runner 异常仍向上抛**（不做成返回值）：保留 Runtime NACK → Console 502
  `COMMAND_REJECTED` 的既有协议语义与调用栈可观测性；释放后重试不会再撞 `in_progress`。
- **no_runner 仍返回 `no_runner`**：Console 仍是 503 `APPROVAL_RUNNER_UNAVAILABLE`
  （「可重试」变成真实可重试），响应里 `item.status` 已是 `failed`。
- 重试路径：`decide()` 对非 `pending` 是 no-op（存储状态仍 `approved`）→ `claim()` 成功 →
  执行 → `mark_executed()`；并发/重复批准仍最多执行一次（第三个请求 `already_executed`）。

### 2.4 MINOR 同批

| 编号 | 修复 |
|---|---|
| MINOR-01 | `console/api/routes/resources.py`：`channel_approve` 的 `except ApiError` 分支**先统一记 failure 审计**（含未映射错误码，如 runner 异常导致的 `COMMAND_REJECTED`）/`db.commit()`，再 `raise`/按映射改抛 —— 之前最需要留痕的失败反而没审计 |
| MINOR-03 | 删除 `resources.py` 末尾与 `_target_hint` 完全同体的死代码 `target_hint`（全仓库无调用） |
| MINOR-04 | `schemas.py` 增 `field_validator("approval_id")`：`strip()` 后为空 → 400 `VALIDATION_ERROR`（原空白串会下发 Runtime 变 502 `APPROVAL_ID_REQUIRED`），并返回 strip 后的值 |

## 3. 用例与变异验证

新增用例（均在既有文件内，不新建平行测试目录）：

| 文件 | 用例 | 覆盖 |
|---|---|---|
| `tests/test_wecom_channel.py` | `test_approval_state_reports_failed_without_lying` | `failed` 派生 + `executed` 优先 |
| 同上 | `test_runner_exception_releases_claim_and_retry_executes_once` | runner 抛错 → `claimed=false`/`failed=true` 落盘（含重载校验）→ 重试 `executed` → 重放 `already_executed`，成功执行仅一次 |
| 同上 | `test_no_runner_releases_claim_so_approval_is_retryable` | `no_runner` → `failed` + claim 释放 → 接入 runner 后重试 `executed` |
| `tests/test_def015_approval_control_api.py` | `test_approve_runner_failure_is_failed_in_list_and_retryable` | Runtime NACK → 502 `COMMAND_REJECTED` → 列表 `status=failed` + `?status=failed` 过滤 → 再次批准 200 `executed` → 重放 200 `already_executed`；**审计含 COMMAND_REJECTED failure（MINOR-01）** |
| 同上 | `test_approve_no_runner_is_503_and_retryable` | 503 `APPROVAL_RUNNER_UNAVAILABLE` → 列表 `failed` → 重试 200 `executed`；审计 failure→success |
| 同上 | `test_approve_blank_approval_id_is_400_validation_error` | `"   "` → 400 `VALIDATION_ERROR`，**不下发命令**（MINOR-04） |

**变异验证**（改动后临时注入缺陷 → 用例必须失败 → 还原，三次全部被捕获）：

| 变异 | 捕获用例 | 失败信息 |
|---|---|---|
| 去掉异常分支的 `release()` | `test_runner_exception_releases_claim_and_retry_executes_once` | `assert (True is False)` — `claimed` 仍为 true |
| 去掉 `no_runner` 分支的 `release()` | `test_no_runner_releases_claim_so_approval_is_retryable` | `assert 'approved' == 'failed'` |
| 恢复 MINOR-01 旧行为（未映射错误码不写审计） | `test_approve_runner_failure_is_failed_in_list_and_retryable` | `AssertionError: runner 失败必须留痕` |

证据：`docs/evidence/def015/fix_r1/mutation_check*.log`。

### 3.1 独立探针（与审查方同一套真实装配）

`docs/evidence/def015/fix_r1/probe_after_fix.py`（真实 `runtime.service.create_app` → 真实
`_channel_command` 闭包 → 真实 `ChannelManager`/`WeComChannel`/`ApprovalStore`）→
`RESULT: PASS`，`probe_after_fix_stdout.txt`：

```
wecom-broken handle: approval_required 31a3ce31-…
  approve#1 raised: RuntimeError runner 临时故障
  A#1 stored: {'status': 'approved', 'executed': False, 'claimed': False, 'failed': True}
  A#1 派生 status: failed
  approve#retry: {"ok": true, "result": {"status": "executed", ...}}      ← runner 恢复后重试成功
wecom-norunner handle: approval_required 3f72c1fd-…
  approve#1: {"ok": false, "result": {"status": "no_runner", ... "item": {..."status":"failed"}}}
  B#1 stored: {'status': 'approved', 'executed': False, 'claimed': False, 'failed': True}
  approve#retry: {"ok": true, "result": {"status": "executed", ...}}      ← 接入 runner 后重试成功
  A 落盘重载: {'executed': True, 'claimed': True, 'failed': False}        ← 成功终态落盘
```

审查方原探针（未修改脚本）在修复后的输出对比
（`probe_reviewer_failpaths_after_fix_stdout.txt`）：

| 输出项 | 修复前（R1 证据） | 修复后（本次亲跑） |
|---|---|---|
| runner 异常后 `stored.claimed` | `True` | **`False`**（已释放） |
| runner 异常后派生 `status` | `approved` | **`failed`** |
| 重试（runner 仍坏） | `in_progress` → 永久 409 | 再次抛出 `RuntimeError`（仍可重试，不再是 in_progress） |
| no_runner 后重试 | `in_progress` → 永久 409 | 仍 `no_runner`（503 语义），runner 接上即成功（见上 §3.1 探针） |


## 4. 契约（两副本逐字节）

```
.venv/bin/python scripts/export_openapi.py \
  --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json
→ 两处各 81 paths（与修复前一致）
sha256 4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc（原 8a90be05…）
  ├─ 项目级 /opt/data/projects/flash-agent/docs/contracts/openapi.json
  └─ 仓库副本 backend/flash-agent-backend/docs/contracts/openapi.json
```

diff 范围仅：`ChannelApprovalOut` 描述 + `status` 枚举、`approvals` 的 Query pattern/描述/
summary、`approve` 描述（失败可重试语义）。`tests/test_openapi_contract_sync.py` 通过。

## 5. 全量 pytest（跑一次）

```
.venv/bin/python -m pytest -o addopts="" \
  --junitxml=docs/evidence/def015/fix_r1/pytest_full.xml \
  > docs/evidence/def015/fix_r1/pytest_full.log 2>&1
→ exit=0，junit: tests=609 failures=0 errors=0 skipped=1
   608 passed, 1 skipped in 428.48s (0:07:08)   [基线 R1：603 tests / 602 passed / 1 skipped]
```

新增 6 条用例全绿；日志 `docs/evidence/def015/fix_r1/pytest_full.log`，摘要
`pytest_full_summary.txt`，junit `pytest_full.xml`。

## 6. 已知边界 / 剩余风险（据实说明，未在本卡范围）

1. **Runtime 进程崩溃/被 kill 在执行中途**：`claimed=true` 已落盘，重启后仍是
   `approved+claimed`（重试 409）。本次**不做自动回收**——无法判定业务写是否已落地，自动释放
   等于引入双重执行风险（fail-closed 方向不变）。建议后续加「控制面人工释放（reset）」显式入口，
   由人承担判定，而不是隐式回收。
2. **取消（`CancelledError`，Runtime 侧 `wait_for(timeout)`/停机）**一并按失败释放并标 `failed`：
   与 runner 异常同等语义（本次尝试失败、可重试）。若 runner 在被取消前已部分落库，重试会二次
   执行——这与「runner 抛错后允许重试」是同一类不可避免的风险，是卡片要求「可再次批准」的必然
   取舍；不选自动重试，由人决定。
3. **失败项不支持「拒绝」关闭**：`approve(approved=false)` 对 `failed` 仍返回 `already_decided`
   （未在卡片要求内，保持既有「拒绝只对 pending 生效」语义）。若 runner 长期不可用，该项会停在
   `failed` 作为待处理信号。
4. 前端需接 `failed`：列表/过滤已就绪，UI 展示由 lead 安排的前端卡承接。

## 7. 交付物清单

- 代码：`runtime/channels/wecom.py`、`console/api/schemas.py`、`console/api/routes/resources.py`
- 用例：`tests/test_wecom_channel.py`、`tests/test_def015_approval_control_api.py`
- 契约：两副本 `docs/contracts/openapi.json`（字节一致）
- 证据：`docs/evidence/def015/fix_r1/`（定向用例日志、变异日志、契约 sha、全量 pytest 日志+junit+摘要）
- commit：`ba93711`（代码+用例）、`df6e357`（契约重导出），**未 push**
