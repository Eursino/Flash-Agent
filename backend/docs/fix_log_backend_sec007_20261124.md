# SEC-007 高风险操作二次确认闸（后端修复日志）

- 卡片：`t_1852d808`（P1，审计矩阵 G-22）
- 日期：2026-11-24
- 结论：**后端强制闸已落地**。高风险 MCP 变更、容器重建（recreate）、密钥轮换/删除/rekey
  在**没有已确认凭据**时一律 403/409 拒绝，且拒绝路径留审计；有凭据时执行成功并记录确认人。
  前端对话框不再是防线（绕过前端直接打 API 同样被拒），前端配套卡随后。

## 1. 缺陷回顾（修复前）

审计矩阵原文：「高风险 MCP/密钥修改二次确认：密钥修改无二次确认；MCP 高风险审批未实现」。

实测修复前行为：

| 动作 | 修复前 | 风险 |
|---|---|---|
| `POST /secrets/{id}/rotate` | 只要 `secrets:write` 直接改密文 | 会话被劫持即静默换掉生产密钥 |
| `DELETE /secrets/{id}` | 直接删（仅查引用/绑定） | 误删/恶意删密钥无第二道人工确认 |
| `POST /secrets:rekey` | 直接全库重加密 | 主密钥误轮换无拦截 |
| `POST /mcp-servers`（`risk_level=privileged`） | 直接创建 | 一次性引入高危工具，无审批 |
| `PATCH /mcp-servers/{id}`（升到 privileged / 改组白名单） | 直接改 | 权限提升无人知 |
| `POST /runtimes/{id}/operations`（`recreate`） | 只校验 `runtimes:operate` + Idempotency-Key | 容器重建是不可逆动作，无二次确认 |

## 2. 变更清单

### 新增

| 文件 | 作用 |
|---|---|
| `console/db/models.py`（`Confirmation`） | `fa_confirmations` 表：动作/目标/内容摘要/一次性 token 摘要/状态机/确认人/执行人 |
| `console/migrations/versions/0007_confirmations.py` | 建表 + 2 个索引，`user_version = 7`（含 downgrade） |
| `console/services/confirmation_service.py` | 受保护动作登记表、摘要计算、发起/确认/执行校验/消费、拒绝审计 |
| `console/api/routes/confirmations.py` | `POST /confirmations`、`POST /confirmations/{id}/confirm`、`GET /confirmations`、`GET /confirmations/{id}` |
| `console/api/schemas.py` | `ConfirmationCreate` / `ConfirmationConfirm` / `ConfirmationOut` / `ConfirmationCreatedOut` |
| `tests/confirm_helpers.py` | 测试辅助：发起 + 确认 → 可直接附加的 header |
| `tests/test_sec007_confirmation_gate.py` | 18 个效果级用例（见 §5） |

### 修改（闸门接入点）

| 文件 | 变更 |
|---|---|
| `console/api/routes/secrets.py` | rotate / delete / rekey 接入闸门；审计带 `confirmation`（可读 detail） |
| `console/api/routes/resources.py` | MCP create / patch / delete 接入闸门（按**变更后有效风险级**判定）；审计带 `confirmation`。**R1**：delete 执行后消费凭据；`POST /mcp-servers/{id}/discover` 在写缓存前接入同一把闸门（见 `fix_log_backend_sec007_r1_fixes_20261124.md`） |
| `console/services/confirmation_service.py` | **R1**：`intent_sha256` 由裸 sha256 改为服务端密钥 HMAC-SHA256（`intent_hmac_key()`），摘要不可离线重算 |
| `console/api/routes/ops.py` | `operation_type == "recreate"` 接入闸门（参数校验之后、建 Operation 之前） |
| `console/api/routes/health.py` | `EXPECTED_TABLES` 28 → 29（0007 新增一张表） |
| `console/config.py` | `confirmation_ttl_seconds=300`、`confirmation_require_second_approver=False` |
| `console/main.py` | 注册 `confirmations` 路由 |
| `docs/contracts/openapi.json`（两份副本） | 重新导出，`cmp` 字节一致 |
| 既有测试 `test_secrets_api` / `test_def016` / `test_review_r5_fixes` / `test_test_feedback_round1` / `test_db_schema` / `test_console_api` / `test_backup` | 适配新闸门与 29 张表 |

## 3. 语义表

### 3.1 受保护动作与判定口径

| action | 所需权限 | target_type | 何时判定为高风险（必须凭据） |
|---|---|---|---|
| `secret.rotate` | `secrets:write`（全局） | `secret` | 总是 |
| `secret.delete` | `secrets:write`（全局） | `secret` | 总是 |
| `secret.rekey` | `secrets:write`（全局） | `secret`（`target_id="all"`） | 总是 |
| `mcp.server.create` | `mcp:write`（全局） | `mcp_server` | 变更后有效风险级 = `privileged` |
| `mcp.server.update` | `mcp:write`（全局） | `mcp_server` | 变更后有效风险级 = `privileged`；**R1 起也覆盖 `POST /mcp-servers/{id}/discover`**（发现会写工具授权、可能抬风险级） |
| `mcp.server.delete` | `mcp:write`（全局） | `mcp_server` | 当前有效风险级 = `privileged` |
| `runtime.recreate` | `runtimes:operate`（+ scope 校验） | `runtime` | 总是 |

权限范围：密钥/MCP 属全局资源，发起与确认凭据都要求**全局范围**写权限；`recreate` 只要求
`runtimes:operate`（不强制全局），否则 runtime/group 范围的运维会被闸门直接夺权——
执行侧仍由 `require_scoped` 复核范围，凭据不能放大 scope。

「有效风险级」= `classify_risk(已发现工具里最坏的一档, 配置 risk_level)`，与 Runtime 侧
审批分级同源，因此「给 read_only 的 server 授权一个 privileged 工具」同样触发闸门。

**不受影响**：`restart` / `start` / `stop` / `config_apply` / `upgrade` 等仍按原权限直接执行；
read_only / business_write 的 MCP 增删改也仍直接执行（闸门范围精确，不是一刀切）。

### 3.2 流程 API

```
POST /api/v1/confirmations
  {action, target_type, target_id, intent, reason?, ttl_seconds?}
  → 201 {data: {id, action, target_id, intent_sha256, status:"pending",
                expires_at, confirm_token: "<一次性明文>"}}

POST /api/v1/confirmations/{id}/confirm
  {token}   # 二次确认：申请人本人持 token 确认（证明持有发起时下发的凭据）
  {}        # 审批：另一位管理员确认（四眼；token 不外传）
  → 200 {data: {status:"confirmed", confirmed_by, confirm_method:"token"|"approver"}}

执行接口附加：
  X-Confirmation-Id: <id>
  X-Confirm-Token:   <confirm_token>
```

### 3.3 错误码（拒绝即拒绝，`outcome=denied` 落审计）

| HTTP | code | 触发条件 |
|---|---|---|
| 403 | `CONFIRMATION_REQUIRED` | 高风险动作但未带 `X-Confirmation-Id` / `X-Confirm-Token` |
| 404 | `CONFIRMATION_NOT_FOUND` | 凭据 id 不存在 |
| 403 | `CONFIRMATION_MISMATCH` | 凭据的 action/target 与本次操作不一致 |
| 403 | `CONFIRMATION_OWNER_MISMATCH` | 凭据不是当前用户发起的（不能拿别人的凭据执行） |
| 403 | `CONFIRMATION_TOKEN_INVALID` | token 与库里摘要不符 |
| 403 | `CONFIRMATION_INTENT_MISMATCH` | 请求内容与确认时的内容摘要不一致（防偷换） |
| 409 | `CONFIRMATION_NOT_CONFIRMED` | 只发起、未确认 |
| 409 | `CONFIRMATION_ALREADY_USED` | 凭据已被使用（一次性，防重放） |
| 409 | `CONFIRMATION_EXPIRED` | 超过 `expires_at`（默认 5 分钟） |
| 409 | `CONFIRMATION_ALREADY_DECIDED` | 重复确认 |
| 403 | `CONFIRMATION_TOKEN_REQUIRED` | 无 token 且确认人 = 发起人（没有第二个人参与） |
| 403 | `CONFIRMATION_SELF_APPROVAL_FORBIDDEN` | `FA_CONFIRMATION_REQUIRE_SECOND_APPROVER=1` 下自审自批 |
| 400 | `CONFIRMATION_TARGET_TYPE_INVALID` / `CONFIRMATION_TTL_INVALID` / `CONFIRMATION_ACTION_UNKNOWN` | 发起参数非法 |

### 3.4 `intent` 约定（前端/调用方必读）

`intent` 必须与**随后执行接口的请求体同形**：

| 动作 | intent |
|---|---|
| `secret.rotate` | `{"value": "<要写入的新值>"}`（只存 sha256，不落明文） |
| `secret.delete` / `secret.rekey` | `{}` |
| `mcp.server.create` | 创建请求体（只含显式提交的字段，等同 `exclude_unset`） |
| `mcp.server.update` | `{"server_id": "<id>", "changes": <PATCH 请求体>}` |
| `mcp.server.update`（用于 `POST /mcp-servers/{id}/discover`） | `{"discover": true, "risk_from": "<当前 risk_level>"}`（**R1**；工具集由远端决定、事前不可知，故不绑定工具名；`403` 的 `details.required_intent` 会回显这份 intent） |
| `runtime.recreate` | `{"params": <已规范化的 params>}` |

## 4. 不变式

1. **闸门在服务端**：三个接入点（secrets / resources / ops）都在业务副作用**之前**校验；
   无凭据时库里的值/行/Operation **确实没变**（测试用 reveal / 列表 / 行数断言，不看返回码）。
2. **一次性**：凭据消费后 `status=consumed`，重放 409；执行失败（如 409 SECRET_IN_USE）
   不消费凭据，可用同一凭据重试（失败不是高危动作）。
3. **绑定内容**：`intent_sha256` 覆盖 action + target_type + target_id + intent（**R1 起为服务端
   密钥 HMAC-SHA256**，无密钥不可离线重算），确认 A 无法执行 B。
4. **不落明文**：库里只存 `token_sha256`（一次性随机 token 的摘要）与 `intent_sha256`；列表/详情
   响应**不含** `confirm_token`（创建响应除外，且只出现一次）。
5. **可追溯**：`confirmation.create` / `confirmation.confirm` / `confirmation.consume` /
   `confirmation.denied` 四类审计事件；被保护操作的审计 `detail.confirmation.confirmed_by`
   给出确认人账号 id（`GET /audit-events?action=secret.rotate` 可直接读到）。
6. **不破坏既有语义**：MCP 名称冲突 409、密钥引用守卫 409 `SECRET_IN_USE`、recreate
   参数校验 400 都在闸门之后仍按原样返回（测试里带凭据复现）。

## 5. 测试证据（效果级）

`tests/test_sec007_confirmation_gate.py`（19 个用例，全部通过）：

| 用例 | 断言的真实行为 |
|---|---|
| `test_secret_rotate_without_confirmation_is_rejected` | 403 + `reveal` 仍是旧值 + 审计有 `confirmation.denied` |
| `test_secret_rotate_with_confirmation_executes_and_is_single_use` | 200 + 新值生效；同凭据重放 409 且值不变 |
| `test_confirmation_is_bound_to_intent_not_just_target` | 确认 A 值、执行 B 值 → 403 `INTENT_MISMATCH`，值不变 |
| `test_unconfirmed_credential_cannot_execute` | 未确认 → 409 `NOT_CONFIRMED`，值不变 |
| `test_wrong_token_and_expired_credential_are_rejected` | 错 token 403；过期 409，值不变 |
| `test_secret_delete_requires_confirmation` | 403 后密钥仍在列表；有凭据 204 后 reveal 404 |
| `test_rekey_requires_confirmation` | 403 时 `key_version=1`；有凭据后 `rekeyed=1`，去掉旧主密钥仍可解密（真重加密） |
| `test_privileged_mcp_create_requires_confirmation` | 403 后 server 数为 0；有凭据 201 且 `risk_level=privileged` |
| `test_low_risk_mcp_create_needs_no_confirmation` | read_only 直接 201（不误拦） |
| `test_mcp_risk_escalation_requires_confirmation` | 403 后仍 `read_only`；有凭据 200 `privileged` |
| `test_runtime_recreate_requires_confirmation` | 403 后 `fa_operations` 行数 0；有凭据 201 且恰好 1 行 |
| `test_recreate_intent_params_must_match` | params 被换掉 → 403 `INTENT_MISMATCH` |
| `test_restart_is_not_gated` | restart 无凭据 201（范围精确） |
| `test_audit_records_confirmer` | `secret.rotate` 审计 `detail.confirmation.confirmed_by` 非空且与 `confirmation.confirm` 的 actor 一致 |
| `test_second_admin_can_approve_without_token` | 第二个 system_admin 无 token 审批 → 发起人执行成功，`confirmed_by=审批人`、`confirm_method=approver` |
| `test_self_approval_forbidden_when_four_eyes_enabled` | 打开四眼开关后自审自批 403 |
| `test_confirmation_list_never_echoes_token` | 列表响应不含 token（含明文不出现） |
| `test_viewer_cannot_issue_or_execute` | viewer 发起确认 403 `FORBIDDEN` |
| `test_scoped_runtime_admin_keeps_its_scope` | runtime 范围的运维能对自己名下 Runtime 走完 recreate；范围外带凭据仍 403（凭据不放宽 scope） |

全量回归：`docs/evidence/sec007/full_pytest.log`（见交付时的 junit 统计行）。
契约：`../../docs/contracts/openapi.json` 与 `docs/contracts/openapi.json` `cmp` 字节一致。

## 6. 前后端契约变更（前端配套卡需要做的事）

1. 高风险操作改为两段式：先 `POST /confirmations`，弹确认框展示 `reason/target/expires_at`，
   用户确认后 `POST /confirmations/{id}/confirm {token}`，再把 `X-Confirmation-Id` /
   `X-Confirm-Token` 附加到原请求上（**同一份 body**，否则 403 `CONFIRMATION_INTENT_MISMATCH`）。
2. 收到 403 `CONFIRMATION_REQUIRED` 时进入确认流程（而不是当成权限错误弹「无权限」）。
3. 审计页可展示 `detail.confirmation.confirmed_by`（「由谁确认」）。
4. 审批工作台可用 `GET /confirmations?status=pending`（需 `audit:read`）。

## 7. 复审关注点

1. **闸门是否漏路**：还有哪些 `secrets:write` / `mcp:write` / `runtimes:operate` 写路径
   （如 `secret-bindings` 增删、`mcp discover`、`upgrade`）应当纳入？本卡按需求原文只覆盖
   rotate/delete/rekey、privileged MCP、recreate。
2. **有效风险级口径**：`mcp.server.delete` 用当前风险级；若 server 曾被降级为 read_only
   但其工具缓存里仍有 privileged 工具，`classify_risk` 会判为 privileged → 仍拦。符合预期。
3. **失败不消费凭据**：执行失败（409/400）时凭据保持 `confirmed`，可用同一凭据重试。
   若复审要求「一次确认只对应一次尝试」，需改成 try/finally 消费。
4. **四眼模式默认关闭**：单管理员部署默认 `FA_CONFIRMATION_REQUIRE_SECOND_APPROVER=0`
   （用一次性 token 作二次确认）；多管理员部署建议置 1，强制「确认人 ≠ 发起人」。
5. **`_deny` 里显式 `db.commit()`**：失败审计必须提交（`get_db` 异常路径会 rollback），
   与既有失败路径审计约定一致。
