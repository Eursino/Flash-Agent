# SEC-007 前端配套修复日志 —— 高风险操作二次确认弹窗/审批流 UI

- 任务：t_c00aa658（frontend_dev）
- 日期：2026-11-24
- 后端基线：`backend/flash-agent-backend` commit `b6d7cf3`（强制闸，勿改动后端）
- 前端基线：代码提交 `a5bd65e` 落于 HEAD `7891187`（UI-12 M-09，t_d8199fa0）。
  本卡运行期间 M-09 三次重提交：`5b04953` → `fd349c0`（自包含 fixture+mock 修正）
  → `7891187`（changed_paths 断言对齐后端语义），均仅动其自有文件，与本卡零交集。

## 1. 实现范围

### 契约与 API 层
- `src/api/generated/openapi.d.ts` / `contract-routes.ts`：按后端契约重生成
  （`npm run generate:api-types` + `generate:contract`，124 routes）。
- `src/api/types.ts`：`ConfirmationCreate/ConfirmationCreated/Confirmation/
  ConfirmationCredential/AuditConfirmationDetail` 等类型（镜像 schemas）。
- `src/api/client.ts`：`RequestOptions.confirmation` → 附加
  `X-Confirmation-Id` / `X-Confirm-Token` 两个 header（头名逐字契约）。
- `src/api/modules/confirmations.ts`：create / confirm / get / list 四端点。
- `src/api/modules/secrets.ts`、`mcp.ts`：rotate/delete/rekey、privileged MCP
  create/patch/delete 增加可选 `cred` 参数（无凭据保持原请求形状，由 403 触发确认流）。

### 确认流核心（三件套）
- `src/utils/confirmation.ts`：动作中文名（逐字镜像后端 GATED_ACTIONS.summary）、
  闸门错误分类（`isConfirmationRequired` / `confirmationRetry` 全码表）、
  MCP 有效风险级（镜像 classify_risk：配置级与工具最坏档取大）、
  审计确认链提取（`auditConfirmation`）、取消错误类型。
- `src/composables/useHighRiskConfirmation.ts`：403 CONFIRMATION_REQUIRED →
  发起凭据（intent 与执行体同形）→ 弹窗 → 本人确认 → 带凭据自动重放原请求；
  INTENT_MISMATCH/NOT_CONFIRMED/EXPIRED/ALREADY_USED/TOKEN_INVALID/OWNER_MISMATCH/
  MISMATCH → 提示并重新发起；取消 → 原请求不发送（幂等）。
- `src/components/HighRiskConfirmDialog.vue`：统一弹窗——action 中文名、目标、
  reason 输入、expires_at 倒计时、确认/取消。

### 四个高风险入口接线
- `SecretsView.vue`：轮换 / 删除 / 主密钥 rekey（rekey 新入口，target_id="all"）。
- `McpView.vue`：privileged 新建 / 变更（变更后有效风险级=privileged）/ 删除；
  read_only/business_write 不受影响、不弹窗。
- `RuntimeListView.vue` / `RuntimeDetailView.vue`：容器重建 recreate
  （intent={params}，与规范化后参数同形）；restart/start/stop 保持原路径不弹窗。

### 审计与审批
- `AuditBackupView.vue`：审计表格新增「确认人」列（`data-test="audit-confirmer"`，
  渲染 `detail.confirmation.confirmed_by` + 确认方式标签 本人确认/他人审批；
  无确认链事件显示 —）；详情抽屉展示确认凭据 id 与确认人。
- `ApprovalWorkbenchView.vue`（新）+ 路由 `/confirmations` + 菜单：
  `GET /confirmations?status=pending`（需 audit:read）；批准 = 空 body confirm
  （method=approver，后端强制 approver≠发起人）；token 永不渲染。

### Mock 闸门镜像（效果级测试的基础设施）
- `src/mocks/db.ts`：新增 `confirmations` 库 + `confirmationSettings`
  （token 仅存 sha256，绝不序列化到响应）。
- `src/mocks/confirmationService.ts` + `handlers/confirmations.ts`：逐条镜像后端
  enforce/confirm/issue/_deny 语义与 GATED_ACTIONS 权限映射；拒绝先审计后抛错；
  失败不消费凭据、成功才 consume。
- `handlers/resources.ts` / `ops.ts`：secret rotate/delete/rekey、privileged MCP、
  recreate 三路径设闸（位置与后端一致：secret.delete 闸先于 404/409；
  recreate 闸在参数校验之后、建 Operation 之前）。

## 2. 测试（全部真实链路，无 API spy 替身）

| 套件 | 用例数 | 口径 |
|---|---|---|
| tests/sec007ConfirmationWire.test.ts | 23 | 真实 MSW × 真实 client：无凭据 403 且副作用未发生→发起→确认→带凭据执行成功；intent 不同形 403；过期/已用/未确认/token 错/owner 错全码表；delete 闸先于 404/409；MCP 只 enforce 不 consume；recreate 幂等回放先闸后放；四眼 approver 通道；token 永不回显；read_only/business_write/restart 不误伤 |
| tests/sec007ConfirmDialog.test.ts | 5 | 真实 SFC × Element Plus × 真实 MSW：rotate 403→弹窗→重放成功；delete 取消不重放；rekey 全库 key_version +1；recreate 落库+consumed；restart 回归零确认记录 |
| tests/sec007AuditWorkbench.test.ts | 4 | 审计「确认人」列（rotate 全链路后渲染 usr-admin+本人确认，无凭据事件 —）；四眼全链路（admin 发起→ops 工作台批准→admin 执行成功，token 永不渲染）；自审拒绝；无 audit:read 显式警告 |
| tests/secretReferrers.test.ts（适配） | — | secret.delete 闸门先于 404/409 的既有用例带凭据适配 |
| tests/secretsViewReferrers.test.ts（适配） | — | 同上（视图层） |
| tests/r4AppliedRecreate.test.ts（适配） | — | recreate 成功用例走三段式凭据 |

本卡 6 套件合计 **69/69 PASS**（gate_card_tests.txt）。

## 3. 三门禁（终态 @ 最终提交树 cae9c03，含 M-09 7891187）

| 门禁 | 结果 | 证据 |
|---|---|---|
| `npm run lint` | rc=0，0 errors / 4 warnings（全部在已提交 M-09 RunnerPolicyView.vue，本卡未触碰） | gate_lint.txt |
| `npm run build`（vue-tsc --noEmit + vite build） | rc=0，✓ built in 20.85s | gate_build.txt |
| `npx vitest run`（全量 27 文件） | **505 passed / 2 failed（507）**；2 条失败均为既存外部契约漂移，本卡零新增 | gate_test.txt |

### 外部失败归因（干净 HEAD worktree 逐条实证）

worktree：`git worktree add --detach <scratch>/sec007_head_check fd349c0`，
node_modules 软链主仓，docs/contracts 与 backend 软链补齐相对路径，
VITE_DEMO_PASSWORD 由 .env 注入（值不落日志）。

| 失败用例 | HEAD 复现 | 归因 |
|---|---|---|
| channelContract × 2（settings-schema 深度相等 / 逐键一致） | fd349c0 干净 worktree 同名同断言复现（wecom.allowed_users.description 等契约漂移，失败 diff 逐字节一致）；7891187 未触碰 channelContract 相关文件，终态仍复现 | 更早已知外部契约漂移，非本卡引入 |
| runnerPolicyContract × 1（无变化不写库 changed_paths） | fd349c0 干净 worktree 同名同断言复现（['runner.max_model_calls','runner.timeout_seconds']） | M-09 mock 断言与后端语义漂移；**M-09 已在 7891187 自行修正断言**（changed_paths 恒为 diff(生效基准, resolved)，与 unchanged 无关），终态全量跑该文件 19/19 通过 |

证据：gate_attribution_head_fd349c0.txt（fd349c0 侧 3 failed | 31 passed，
失败清单与当时工作树全量跑完全一致）。

注：本卡运行早期 HEAD 为 5b04953，当时 runnerPolicyContract 有 6 条失败；
M-09 重提交 fd349c0 后收敛为 1 条，7891187 后归零。
本卡 db.ts 改动经逐行核对为纯新增（confirmations 库），与 M-09 测试状态无耦合
（早期「工作树 1 失败 vs HEAD 6 失败」的差异即源于 HEAD 迁移，非本卡影响）。

## 4. 已知噪声（不影响判定）

- jsdom `Error: connect ECONNREFUSED 127.0.0.1:3000`：个别组件对本地后端的
  探测性 XHR，相关套件全绿，非本卡引入。
- vite build >500 kB chunk 警告（element-plus 1,074.24 kB）：既存。

## 5. 安全口径

- confirm_token 仅创建响应回显一次，内存短暂持有；不落日志/持久化/渲染/审计展示
  （测试断言 document.body 不含 token；mock 仅存 sha256）。
- 403 CONFIRMATION_REQUIRED 一律进入确认弹窗，不显示为「权限不足」。
- 弹窗取消不发送原请求（幂等）；凭据错误全码表提示并重新发起。
- DEMO_PASSWORD 仅经环境变量注入（.env），测试日志零回显。