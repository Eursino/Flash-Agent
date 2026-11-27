# v1.1.1 FIX-D8 — 审批 UX 统一 inbox + 决策框 + 批准反馈/历史（t_d2405d8b）

分支 `v1.1.1/fix-d8`，基线 frontend main `25b96e8`。未 push、未改 main、未触碰后端。

## 根因（对应工程日志 D8 四条）

1. 审批分散两入口：SEC-007 确认单工作台（/confirmations）与 WC-006 通道写审批（/channels/{id}/approvals）互不可见。
2. agent 通道审批不在「高风险审批工作台」→ 用户找不到待办。
3. 批准后被默认 pending 过滤立即滤掉，记录「瞬间消失」，无执行结果反馈。
4. 操作列预设立场的「批准/拒绝」双按钮，无详情审视、无二次确认。

## 修复设计

- **统一 inbox**（`ApprovalWorkbenchView.vue` 重写）：前端聚合现有 API——`confirmations.list` + `channels.list` → 逐通道 `approvals`（每源上限 100，paginate page_size=100）；按来源标注（高风险确认单 SEC-007 / 通道写审批 WC-006）+ 来源筛选 + 状态筛选（默认待办 pending / 全部状态查历史）。单通道失败（如 503 CHANNEL_RUNTIME_OFFLINE）来源级明示、不阻塞其余来源。**未新增后端端点**（契约无全局 approvals API，按卡纪律先用现有 API 聚合）。
- **共享模型** `src/utils/approvalInbox.ts`（新增）：`ApprovalInboxItem` 统一两源；确认凭据明文永不回显；通道审批 `result` 执行明细不参与渲染；参数键名摘要来自静态形状表（intent 后端只存 sha256，无值可泄）。
- **决策框** `src/components/ApprovalDecisionDialog.vue`（新增）：点「审批」→ 详情（操作/风险级/参数键名摘要，**不展示参数值**）→ 选「同意/拒绝」（未选择时「确认决策」disabled）→ 确认。通道调 `POST /channels/{id}/approve`（decided_by 服务端取登录用户名）；确认单调既有 `confirmations.confirm`。确认单**无服务端拒绝接口** → 拒绝仅本地表态并明示到期失效，不做假拒绝。错误分级：409/404→stale 父视图 reload；503→页面级错误；其余框内明示可重试。
- **反馈/历史**：决策后行**原位更新**为终态（已执行/已拒绝/已确认待执行…）+ 明确结果文案，不自动 reload；`ChannelApprovalsView.vue` 同样改造（单 decide-btn + retention-hint + 全部状态查历史）。UI-01 的 pending 默认与 'all' 哨兵保留。
- 安全口径延续：confirm_token 永不展示/记录；参数值一律不渲染；无新增敏感面。

## 证伪（RED→GREEN，同一测试文件 A/B）

- 基线隔离 worktree `d8-baseline`（detached 25b96e8）：**13 failed / 29 passed**——新增 `tests/approvalInboxD8.test.ts` 11 例全红 + 改写 `tests/sec007AuditWorkbench.test.ts` 2 个流程用例红（旧 UI 无决策框/统一 inbox）；未改动的 channelApprovals/channelApprovalsFilter 保持绿（29 绿含 sec007 权限用例）。
- 修复分支同 4 文件：**42/42 passed**。
- D8 用例刻意不 import 任何新增模块（只按 data-test/文案断言），保证基线可运行并成红。
- 证据：`baseline_ab_25b96e8.txt` / `fix_ab_v111_fix_d8.txt`。

## 三门禁（修复分支最终树实跑）

| 门禁 | 结果 |
|---|---|
| vitest 全量 | **735/735 passed（39 文件）**；基线 724/724（38 文件），+11 为 D8 新用例 |
| build（vue-tsc --noEmit + vite build） | **rc=0**，vue-tsc 零错误，vite 33.83s |
| eslint | **rc=0，0 errors**；8 warnings 为基线既有（ProfileEditorView/RuntimeDetailView multiline 等，基线实测同样 8 条，非本卡引入，按「只 add 本卡路径」纪律不顺手改） |

注：vitest 偶发 2 条 jsdom XHR ECONNREFUSED 127.0.0.1:3000 噪音为基线既有（基线全量同样出现），非测试失败，最终轮未出现。

## 契约同步

- `npm run generate:api-types`：openapi.d.ts +8 行（ChannelApprovalOut 增 decided_actor/decided_via/expires_at；SkillFileOut 增 body）——均为可选字段，来自上游 FIX-BE/D5 已入 monorepo 契约的增量，与本卡审批面直接相关；全量门禁复跑绿。
- `npm run generate:contract`：144 路由无漂移（contract-routes.ts 无 diff）。
- **范围边界（移交 D9-FE）**：monorepo 契约 x-channel-settings-contract wecom 键集 13→15（D9 白名单相关）。FE 快照 tests/contract-snapshot/openapi.json 若同步将致 channelContract 4 例红（前端镜像未更新）——属 D9-FE（t_606b3823）范围，本卡回退快照保持基线 sha 6b385779，已在卡评论请 lead 知会。

## 变更文件

- 新增：`src/utils/approvalInbox.ts`、`src/components/ApprovalDecisionDialog.vue`、`tests/approvalInboxD8.test.ts`
- 修改：`src/views/ApprovalWorkbenchView.vue`（重写）、`src/views/ChannelApprovalsView.vue`、`tests/sec007AuditWorkbench.test.ts`（改走决策框路径 + 批准后原位保留断言）、`src/api/generated/openapi.d.ts`（契约同步）

## 测试工程备注

- jsdom 无布局：EP popper 恒 display:none，下拉选项按唯一文案定位（不做可见性过滤），与既有 channelApprovalsFilter 范式一致。
- initDb 幂等无 resetDb：D8 用例 beforeEach 快照+splice 恢复 channelApprovals 并清空 confirmations，防决策副作用跨用例污染。
- Mock decided_by 取登录用户名（admin）而非 user id；ops(runtime_admin) 无全局 channels:write 不能决策通道审批，但可审批 runtime.recreate 确认单（runtimes:operate）。