# DEF-015 修复日志：企微写审批控制面 API（approvals / approve）

- **任务**：`t_406e2f36`（backend_dev）
- **缺陷**：DEF-015（P1，来源 R2 收尾测试 `t_06e2f720`，构建 `bdf43b21`）
- **需求依据**：WC-006 [P1]「写入型业务任务需确认/审批，并明确最终执行状态」
- **仓库**：`backend/flash-agent-backend`（本地 commit，**未 push**）
- **部署影响**：未改 compose / 镜像 / 容器；本修复需重新构建部署后由 tester 做真机闭环

---

## 1. 缺陷回顾

`write_approval_required=true` 时，写类入站消息被 Runtime 挂起为 `approval_required`
（回复「该任务涉及写操作，需人工审批（approval_id=…）」），但 Console 侧**没有任何审批入口**：

- OpenAPI 79 paths 中 0 条 approval 路由；`GET/POST /channels/{id}/approvals|approve`、
  `GET /api/v1/approvals`、`GET /api/v1/approval` 四探针全 404（`r2c_approval_route_probe.json`）；
- Runtime 侧 `WeComChannel.approve()` 与 `CHANNEL_COMMAND` 的 `approvals`/`approve` 动作已实现，
  只是**控制面无调用点** → 真机写类任务永久挂起、无最终执行状态。

另外修复过程中发现 Runtime 决策语义一处不实：对**已批准/已执行**的审批再发「拒绝」，
`ApprovalStore.decide()` 因状态非 `pending` 不做变更，但 `approve()` 仍返回 `rejected`
——把「未发生的状态变更」报成成功，会让运维/前端误判。本次一并纠正为 `already_decided`。

## 2. 修复内容

### 2.1 Runtime：审批结构对齐 + 决策语义如实

`runtime/channels/wecom.py`

- 新增 `approval_payload()` / `approval_state()`：审批项对外结构（Console 列表与 `approve`
  响应**同源**），字段 `id/status/executed/user_id/chat_type/chat_id/msg_id/text/session_key/
  created_at/decided_at/decided_by/result`；
- `status` 是**派生状态** `pending|approved|rejected|executed`，`executed` 优先于存储状态
  （存储里已执行项仍记为 `approved`）→ 前端/运维可直接判定最终执行状态（WC-006）；
- `ApprovalStore.snapshot()`：暴露全部审批项（新建/已决策/已执行），供控制面列表查询；
- `WeComChannel.approve()`：拒绝只对 `pending` 生效；对已决策项返回 `already_decided`
  且**不再执行**；返回值里的 `item` 统一为对外结构（不再泄漏 `claimed` 等内部字段）。

`runtime/channels/manager.py`

- `approvals()` 返回 `{ok, items, pending, count}`：`items` 为全部审批项（与 Console 契约同源），
  `pending` 保留为「仅待审批」的兼容视图（既有调用点/用例零改动）；
- `approve()` 失败分支返回可判定 `error_code`（`APPROVAL_NOT_FOUND` / `APPROVAL_RUNNER_UNAVAILABLE`），
  Console 据此映射 404/503，而不是笼统 502；
- **原子 `claim` 语义不变**：并发/重复批准仍只有一个执行者，重放返回 `already_executed`。

`runtime/service.py`

- `_channel_command` 的 `approve` 前置校验 `approval_id`（缺失 → `APPROVAL_ID_REQUIRED`）；
  `decided_by` 由 Console 以当前登录用户名下发，缺省仅作兼容兜底。

### 2.2 Console API（`console/api/routes/resources.py` + `console/api/schemas.py`）

| 方法 | 路径 | 权限 | CSRF | 说明 |
|---|---|---|---|---|
| GET | `/api/v1/channels/{channel_id}/approvals` | `channels:read` | — | 列表（`status` 过滤 + 分页，最新在前），经 `_dispatch_channel_command` 下发 `approvals` |
| POST | `/api/v1/channels/{channel_id}/approve` | `channels:write`（全局） | 需要 | body `{approval_id, approved, decided_by?, timeout_seconds?}` |

`approve` 的返回语义（`data.status`）：

| Runtime 结果 | HTTP | `error.code` | 含义 |
|---|---|---|---|
| `executed` | 200 | — | 审批通过且**本次**执行（仅一次） |
| `rejected` | 200 | — | 已拒绝，未执行业务写 |
| `already_executed` | 200 | — | 幂等重放：此前已执行，本次不重复执行 |
| `already_decided` | 409 | `ALREADY_DECIDED` | 已决策（批准/拒绝过），本次未改变状态 |
| `in_progress` | 409 | `APPROVAL_IN_PROGRESS` | 另一并发决策正在执行 |
| `not_found` | 404 | `APPROVAL_NOT_FOUND` | 审批 id 不存在（不泄漏其它通道审批） |
| 未定义状态 | 502 | `APPROVAL_DECISION_FAILED` | 防御性分支（未知结果不假装成功） |

安全口径：

- **决策人以登录会话为准**：`decided_by = principal.username`，body 里的同名参数不采信
  （防冒名审批），用例 `test_approve_uses_logged_in_user_and_replays_already_executed` 断言
  body 传 `attacker` 时下发的仍是 `admin`；
- POST 由既有 `AuthMiddleware` 强制 CSRF（double-submit）+ Origin 校验；
- 审批决策写审计 `channel.approve`（`outcome=success|failure`，`detail` 含 approval_id/status/
  decided_by/runtime_id；失败路径依赖层会 rollback，故显式 `db.commit()` 后才抛错）；
- `_audit()` 增加 `detail` 透传（before/after 仍只存哈希，不改变既有审计口径）。

### 2.3 契约

- `docs/contracts/openapi.json`（仓库副本）与项目级 `../../docs/contracts/openapi.json`
  由 `scripts/export_openapi.py` 同一路径重导出：**79 → 81 paths**，两副本**逐字节一致**
  （`md5 e91f00ae50e2eef9e3c88afe6bfc4d8c`，见 `docs/evidence/def015/openapi_contract_check.txt`）；
- `tests/test_openapi_contract_sync.py` 断言契约与 `app.openapi()` 完全一致（2 passed）。

### 2.4 不变式（未被弱化）

- `write_approval_required=false` 行为不变：写类消息直接进 runner、不产生审批项
  （用例 `test_write_approval_disabled_keeps_direct_execution`）；
- fail-closed 未弱化：审批不存在 → Runtime `ok=False` → 404；Runtime 离线 → 503
  `CHANNEL_RUNTIME_OFFLINE`；runner 未接 → 503 `APPROVAL_RUNNER_UNAVAILABLE`；
- 「最多执行一次」仍由 Runtime 原子 `claim` 保证，Console 不做任何本地状态推断。

## 3. 测试与证据

新增/扩展用例（全部亲跑）：

- `tests/test_def015_approval_control_api.py`（新增 8 例）：契约字段、观察者可读不可决策、
  决策人不可冒名 + `already_executed` 幂等重放、404 `APPROVAL_NOT_FOUND`、
  409 `ALREADY_DECIDED`、CSRF 403 / 400 VALIDATION_ERROR / 404 CHANNEL_NOT_FOUND、
  Runtime 离线 503、审批审计留痕；
- `tests/test_wecom_channel.py`（+3 例）：审批项字段与派生状态（`executed` 优先）、
  pending→approve→只执行一次→重复 approve / 已决策相反决策 `already_decided`、
  免审批通道行为不变；
- `tests/test_wecom_runtime_wiring.py`（既有真机协议级 mock 用例加断言）：`approvals`
  返回的 `items` 与 Console 契约字段一致（pending 阶段 `executed=false`、`decided_at=null`）。

结果：

| 范围 | 结果 | 证据 |
|---|---|---|
| 全量回归（603 项） | **602 passed / 0 failed / 0 error / 1 skipped**（409.83s，junit `tests=603 failures=0 errors=0 skipped=1`） | `docs/evidence/def015/pytest_full_after_def015.log`、`..._summary.txt` |
| DEF-015 + 企微通道/接线 | 22 passed | `docs/evidence/def015/pytest_def015_approval_and_wecom.log` |
| Console 审批 API | 8 passed | `docs/evidence/def015/pytest_def015_console_api.log` |
| 契约同步 | 2 passed（两副本字节一致） | `docs/evidence/def015/pytest_openapi_contract_sync.log` |

## 4. 真机闭环建议（tester 复跑用）

人类已在部署 `bdf43b21` 上产生**真实 pending 审批**：

- `approval_id=cc542605-e4fe-49d8-ae8f-a57680f42f58`
- 通道 `qa-test-wecom`，`user_id=ZhuJun`，入站文本「新建一个测试任务：R2-WRITE-B」

部署本修复后（需重建 Console/Runtime 镜像，属 lead/tester 决策，本次未改 compose/镜像）：

1. 用该通道 id 调 `GET /api/v1/channels/{channel_id}/approvals` → 应能看到该 pending
   （若部署重建时 runtime 状态目录被清空，则该 pending 随 `wecom_approvals.json` 丢失，
   重新发一条写类消息即可产生新的 pending）；
2. `POST /api/v1/channels/{channel_id}/approve {approval_id, approved:true}` → `status=executed`
   （约 10~60s，取决于 model/runner），企微侧收到最终执行结果；
3. 再次同样 POST → `status=already_executed`（200），runner 不再执行；
4. 另一条 pending 用 `approved:false` → `status=rejected`；对同一 id 再批准 → 409 `ALREADY_DECIDED`。

## 5. 变更文件

- `runtime/channels/wecom.py`（approval_payload / snapshot / 决策语义）
- `runtime/channels/manager.py`（approvals 结构 / approve error_code）
- `runtime/service.py`（approve 入参校验）
- `console/api/routes/resources.py`（GET approvals / POST approve / audit detail / 错误映射）
- `console/api/schemas.py`（ChannelApprovalOut / ChannelApproveRequest / ChannelApproveOut）
- `docs/contracts/openapi.json`（+ 项目级副本，81 paths）
- `tests/test_def015_approval_control_api.py`（新增）
- `tests/test_wecom_channel.py`、`tests/test_wecom_runtime_wiring.py`（扩展）
- `docs/evidence/def015/`（本次证据）

## 6. 复审关注点（backend_reviewer）

1. `decided_by` 身份口径（服务端以登录用户为准，body 不采信）是否符合安全预期；
2. 404/409 映射与 `already_executed` 走 200 的取舍（幂等重放 vs 冲突）；
3. 失败路径审计 `db.commit()` 的先后与事务语义；
4. 未改动 `write_approval_required=false` 与 fail-closed 的证据是否充分；
5. 契约两副本一致性、OpenAPI 中 404/409/503 的声明是否够用。
