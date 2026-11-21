# 代码审查报告：DEF-015 企微写审批控制面快审（R1）

- 审查人：backend_reviewer（独立复核，只审查不修改）
- 日期：2026-11-21
- 任务：kanban `t_7d293b24`（新会话接力，A1 崩溃未产出，本轮从头执行）
- 审查对象：`backend/flash-agent-backend` @ `66aa936`（`79f4ef0` 审批语义/结构对齐 → `db3ca8c` Console 写审批 API → `66aa936` 契约重导出 + 证据入库）
- 缺陷证据：`docs/evidence/test_r2/r2c_approval_route_probe.json`（4 个候选路径全 404，`verdict=CONFIRMED_MISSING`）、`r2c_b4_approval_mock.json`（写任务挂起 `approval_id=2c1e8670…` 无控制面可批准）；R2 报告 §11.4
- 结论：**approved = false**（0 BLOCKER / **1 MAJOR** / 4 MINOR / 4 INFO / security_issues = 0）

```
工作树状态：HEAD=66aa936；审查期间未修改被测代码（git status 仅我导出契约时产生的 var/ 临时文件，已清理）。
            所有变异/探针均在独立临时库与 scratch 目录内完成。
```

---

## 一、核销表（逐项独立验证，不采信自报）

| # | 审查重点 | 结论 | 关键证据 |
| --- | --- | --- | --- |
| 1 | approvals/approve API 亲测（隔离实例）：pending 可见 / 批准执行一次 / 拒绝终态 / 重复决定 409 `ALREADY_DECIDED` / 404 / `channels:write`+CSRF / 未认证 401 | ✅ 核销（32/32 PASS） | §二；`docs/evidence/def015/reviewer_r1/{probe_api.py,probe_stdout.txt,probe_result.json}` |
| 2 | runtime `_channel_command` 对齐 + 状态派生 + fail-closed 不弱化；`write_approval_required=false` 行为不变 | ⚠️ 部分核销（对齐/派生/fail-closed 成立；**失败路径见 MAJOR-01**） | §三；`probe_failpaths_stdout.txt` |
| 3 | 契约 81 paths 逐字节一致 | ✅ 核销（sha256 四文件一致） | §四；`openapi_sha256.txt` |
| 4 | 全量 pytest 一次 | ✅ 核销（603 tests / 0 failed / 1 skipped） | §五；`reviewer_full.xml` |
| 5 | 新发现问题分级 | 0 BLOCKER / 1 MAJOR / 4 MINOR / 4 INFO | §六 |

---

## 二、API 亲测（隔离实例，真实 Runtime 代码路径）

**不采信仓库用例的断言**：探针自建 `console.main.create_app`（真实 alembic 迁移库、真实登录/会话/CSRF/角色），
并把替身 hub 的 `send_command` 真正接到 **`runtime.service.create_app` 内的 `_channel_command` 闭包**
（该闭包由 `control_client.channel_command_handler` 取回），再落到**真实 `ChannelManager`→`WeComChannel`→`ApprovalStore`（真实落盘）**。
ACK 结构按 `runtime/control_client.py:387-415` 的 `_handle_channel_command` 原样构造（`ok`/`error_code`/`result`）。

命令：`.venv/bin/python <evidence>/probe_api.py` → `exit=0`，**32/32 PASS**（`probe_stdout.txt` / `probe_result.json`）

| 场景 | 实测结果 |
| --- | --- |
| 未认证 `GET /channels/{id}/approvals` | 401 `UNAUTHENTICATED` |
| viewer（`channels:read`）列表 | 200，`total=3`，全部 `status=pending` |
| viewer 决策 `POST /approve` | 403 `FORBIDDEN`（「需要全局范围权限: channels:write」） |
| admin 无 `X-CSRF-Token` | 403 `CSRF_INVALID`，runner 未被调用 |
| 批准 pending | 200 `status=executed` / `executed=true`，runner 调用 **+1** |
| 同一审批再批准 | 200 `status=already_executed`，runner 调用 **+0**（幂等重放不重复执行） |
| 已执行项再拒绝 | 409 `ALREADY_DECIDED`（终态不可翻转） |
| 拒绝 pending | 200 `status=rejected`、`executed=false`，无 runner 调用；再批准 → 409 `ALREADY_DECIDED` |
| 未知 `approval_id` | 404 `APPROVAL_NOT_FOUND` |
| 未知 channel | 404 `CHANNEL_NOT_FOUND` |
| 跨通道审批 id（用 free 通道批准 review 的 id） | 404 `APPROVAL_NOT_FOUND`（不泄漏/不越权） |
| 列表派生状态 | 已执行项 `status=executed`（`executed` 优先于存储的 `approved`） |
| `?status=pending/rejected` 过滤 | total=1 / 1 |
| 分页 `?page=1&page_size=2` | `total=3`，`items=2`（最新在前） |
| 非法 `status` 参数 | 400 `VALIDATION_ERROR`（pattern 生效） |
| Runtime 离线 | `GET`/`POST` 均 503 `CHANNEL_RUNTIME_OFFLINE`，未执行 |
| `decided_by` 防冒名 | body 传 `"冒名者"`，落库仍为登录用户 `admin` |
| 审计 | `channel.approve` 7 条：3 success / 4 failure，`detail_json` 均含 `channel_id`+`approval_id` |
| 落盘与内存 | `wecom_approvals.json` 与内存一致（executed/rejected/pending 各归位） |

> 说明：Console 的分页是「Runtime 全量返回后本地窗口」，无 N+1；审计失败路径显式 `db.commit()` 后才抛错（`resources.py:939-951`），实测 4 条 failure 审计确实落库。

---

## 三、Runtime 对齐 / 状态派生 / fail-closed 不弱化

1. **`_channel_command` 对齐**（`runtime/service.py:164-190`）：`approvals` → `channel_manager.approvals(name)`；`approve` → 先 `strip()` 校验 `approval_id`，空则 `APPROVAL_ID_REQUIRED`（实测返回 `{"ok": false, "error_code": "APPROVAL_ID_REQUIRED"}`），再调 `manager.approve(...)`。`decided_by` 由 Console 下发、缺省兜底 `"console"`。
2. **manager 结构同源**（`runtime/channels/manager.py:555-601`）：`items` 用 `approval_payload` 逐项派生，`pending` 兼容保留，`count` 全量；失败映射 `not_found→APPROVAL_NOT_FOUND`、`no_runner→APPROVAL_RUNNER_UNAVAILABLE`，Console 据此映射 404/503（实测命中）。
3. **状态派生如实**（`wecom.py:288-311`）：`approval_state()` = `executed` 优先，其余取存储 `status`（非法值回落 `pending`）；`decide()` 只对 `pending` 生效，对已决策项的相反决策返回 `already_decided`（旧实现把「已执行后拒绝」谎报 `rejected` 的问题已修）。实测拒绝终态、已执行后拒绝 409 均正确。
4. **fail-closed 未弱化**：`handle()` 中 `write_approval_required and is_write_task(text)` → 先建审批项再回执，不做任何预执行（`wecom.py:434-447`，实测 `status=approval_required` 且 runner 未被调用）；`claim()` 仍是同步原子领取（`wecom.py:269-281`）。
5. **`write_approval_required=false` 行为不变**：同配置通道写文案 → `status=replied`（直接执行）、审批列表 `total=0`（实测），与修复前一致。

---

## 四、契约 81 paths 逐字节（自行重导出）

```
.venv/bin/python scripts/export_openapi.py \
  --output /opt/.../openapi_project.json --repo-output var/openapi_review_copy.json
→ 两处各写出 81 paths
sha256: 8a90be057bfd3a47b497ef88ff4d12766e239d2dc26899ac54676d5a3df70dd9
  ├─ 重导出（项目级输出）
  ├─ 重导出（仓库内输出）
  ├─ /opt/data/projects/flash-agent/docs/contracts/openapi.json（项目级）
  └─ backend/flash-agent-backend/docs/contracts/openapi.json（仓库级）
cmp 两两：BYTE_IDENTICAL
```

`/api/v1/channels/{channel_id}/approvals`（GET）与 `/api/v1/channels/{channel_id}/approve`（POST）均在契约内，`ChannelApprovalOut`/`ChannelApproveRequest`/`ChannelApproveOut` 三个 schema 完整（决策语义、CSRF/权限约束写在 description 内）。基线 79 → 81 paths，新增恰为 2 条。

---

## 五、全量回归（独立复跑一次）

```
cd backend/flash-agent-backend
.venv/bin/python -m pytest -q --junitxml=<evidence>/reviewer_full.xml > <evidence>/pytest_full_reviewer.log
exit=0
junit 独立核对：tests="603" failures="0" errors="0" skipped="1"  time="453.4s"
（即 602 passed / 1 skipped / 1 warning，与修复方自报 602 passed/1 skipped 一致；
  注：本项目 pytest 终端摘要行在重定向时未落盘，故计数以 junit XML 为准）
```

---

## 六、新发现问题

### MAJOR-01　批准执行失败后审批被永久 claim，且列表/接口把「已卡死」报成 `in_progress`

- **位置**：`runtime/channels/wecom.py:462-508`（`approve`）、`runtime/channels/wecom.py:269-281`（`claim`）、`console/api/routes/resources.py:956-990`
- **问题**：`claim()` 成功（`claimed=true` 落盘）之后才调用 runner，但
  - runner 抛异常 → `wecom.py:500-502` 直接冒泡（Runtime NACK → Console 502 `COMMAND_REJECTED`），**claim 不释放**；
  - `no_runner`（`:498-500`）返回 `APPROVAL_RUNNER_UNAVAILABLE`（Console 503，语义上暗示「可重试」），**claim 也不释放**。
  之后任何重试：`decide()` 对非 pending 无效 → `claim()` 返回 False → `item.status == "approved" and not executed` → 判为 **`in_progress`** → Console 409 `APPROVAL_IN_PROGRESS`，**永久如此**。
- **实测**（`probe_failpaths_stdout.txt`）：
  ```
  runner 抛错：approve#1 raised RuntimeError → 存储 {status: approved, executed: false, claimed: true}
              列表派生 status=approved（既非 executed 也非 rejected）
  approve#retry → {"status": "in_progress", ...}         ← 永远 409
  no_runner ：返回 {"ok": false, "result.status": "no_runner"}，同样 claimed=true 不可恢复
  ```
- **影响**：一次瞬时 runner 故障即让该写任务永久不可执行（业务写丢失、审批列表却显示 `approved`），控制面**没有任何重试/释放入口**，只能手工改 `wecom_approvals.json` 或丢弃状态目录；且「in_progress」是失实状态（无任何执行在进行），与本次修复宣称的「决策语义如实」相悖。DEF-015 之前该端点不存在（证据探针 404），因此这是**新控制面暴露出来的可运维死角**，属 correctness 而非纯健壮性。
- **建议修复**（小改动）：`no_runner` 与 runner 异常分支调用新增的 `ApprovalStore.release(approval_id)`（`claimed=false` 落盘），派生状态新增 `failed`（列表可见、可重试）；或把 `claim` 放在 `try/finally` 内，异常即回滚领取。Console 侧把 `failed` 映射为 409/422 并允许再次批准；同时补「runner 异常后重试成功」用例。
- **安全侧**：无双重执行风险（fail-closed 方向正确），不计 security_issues。

### MINOR

| 编号 | 位置 | 问题 | 建议 |
| --- | --- | --- | --- |
| MINOR-01 | `console/api/routes/resources.py:939-941` | 未映射错误码（如 Runtime NACK `COMMAND_REJECTED`、`APPROVAL_DECISION_FAILED`）直接 `raise`，**不写审计**——恰好覆盖 runner 异常这类最需要留痕的失败 | 在 `raise` 前统一记 `outcome="failure"` 审计（与已映射分支同构） |
| MINOR-02 | `resources.py:939-953` / `manager.py:597-601` | 404 响应 `code=APPROVAL_NOT_FOUND` 但 `message` 是通用「通道命令失败」，运维不可读 | manager 返回值带 message，或 Console 按 code 补默认文案 |
| MINOR-03 | `resources.py:997-1003` | 残留重复函数 `target_hint`（与 `:863 _target_hint` 完全同体），全仓库无调用，死代码 | 删除 |
| MINOR-04 | `console/api/schemas.py:833` + `runtime/service.py:176-179` | `approval_id` 仅 `min_length=1`，空白串 `" "` 通过校验 → Runtime `APPROVAL_ID_REQUIRED` → Console 502（应为 400 参数错误） | schema 加 `field_validator`：`strip()` 后非空 |

### INFO

| 编号 | 说明 |
| --- | --- |
| INFO-01 | `GET approvals` 只要求 `channels:read`（不 `require_global`），与其它读端点一致；审批 `text`/`user_id` 对 viewer 可见，按现有 RBAC 设计可接受，如需收敛另开需求 |
| INFO-02 | `ChannelApprovalOut.status` 为自由字符串（`schemas.py:813`），建议改 `Literal["pending","approved","rejected","executed"]`（若采纳 MAJOR-01 再加 `failed`），让契约真正约束取值 |
| INFO-03 | `runtime/service.py:180` `payload.get("approved", True)` 缺省放行：Console 必填故不可达，但旁路直连 Runtime 时会默认批准；建议后续改「缺失即拒」 |
| INFO-04 | `resources.py:851-861` `_approval_items` 用 `items.reverse()` 依赖 Runtime「按创建顺序返回」这一隐性契约；建议 docstring 写明或按 `created_at` 显式排序 |

---

## 七、测试缺口

1. **runner 异常 / no_runner 后的 claim 释放与重试**：无用例（`tests/test_wecom_channel.py` 仅覆盖并发 claim 与字段结构），MAJOR-01 因此漏网。
2. 空白 `approval_id`（`" "`）的 400 语义无用例。
3. `GET approvals` 在「Runtime 全量返回 + Console 分页」下 `total` 与截断语义无用例（当前实现 total=全量，行为合理但未固化）。

## 八、正向观察

- 权限与防冒名设计正确：`require_global(CHANNELS_WRITE)` + 中间件强制 CSRF/Origin + `decided_by` 只取登录用户名（body 冒名被忽略，实测）。
- 「最多执行一次」由 Runtime 原子 claim 保证，Console 不本地推断状态；重复批准 200 `already_executed`、已决策 409 `ALREADY_DECIDED` 语义清晰且实测一致。
- 404 不泄漏其它通道审批（跨通道 id 实测 404）；失败分支显式 `db.commit()` 保留审计，实测 4 条 failure 落库。
- 契约同步严谨：81 paths、项目级与仓库级两副本逐字节一致（sha256 四文件相同）。
- 新增用例 `tests/test_def015_approval_control_api.py`（349 行）+ `test_wecom_channel.py`（+18 行）覆盖面到位，只是未覆盖失败分支。

## 九、结论

**approved = false**（0 BLOCKER / 1 MAJOR / 4 MINOR / 4 INFO / security_issues = 0）

- DEF-015 的**验收项全部通过**（API 可达、权限/CSRF/401/404/409/幂等一次执行、状态派生、契约 81 = 逐字节、全量 603 tests 0 failed）。
- 唯一阻塞项 **MAJOR-01**：批准执行失败（runner 异常 / `no_runner`）后 claim 不释放，审批永久卡死并被报成 `in_progress`，控制面无恢复入口。修复面很小（释放 claim + 增加 `failed` 派生状态 + 补 1 条用例），修完可复审放行。
- MINOR/INFO 建议随修复批一并处理（MINOR-01 审计缺失、MINOR-03 死代码、MINOR-04 空白 id 应为 400）。
