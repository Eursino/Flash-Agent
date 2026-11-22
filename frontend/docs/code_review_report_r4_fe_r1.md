# 前端代码审查报告（R4 修复快审 · applied 生命周期态 + 重建入口 + O-3）

## 基本信息

- 项目：FlashAgent Console 前端（`frontend/flash-agent-frontend`）
- 审查范围：`091c179..8172dd1` 共 5 commit（代码 HEAD `2dccf75`，其后 `f67201b`/`8172dd1` 仅证据/日志归档）
  - `ca48356` BUG-R4-001 applied 派生生命周期态全链路同源 + O-3 基线载入提示
  - `4c605b8` BUG-R4-004 Runtime 重建（recreate）入口 + mock 操作契约镜像
  - `2dccf75` 17 新用例（`tests/r4AppliedRecreate.test.ts`）
- 审查日期：2026-11-22 16:49 UTC
- 审查方式：静态审查 + **真实浏览器（Chromium/CDP）亲走** + 真实后端（隔离新库，`uvicorn` 18099 + 同源反代 5180 伺服生产包）+ 变异实验
- 审查结果：**✅ 通过（approved）**

## 审查汇总

- 🔴 BLOCKER：**0**
- 🟡 MAJOR：**0**
- 🟢 MINOR：**5**
- ⚪ INFO：**4**

## 核销表（完成定义逐项）

| # | 检查点 | 结论 | 独立证据（本次审查实测） |
|---|--------|------|--------------------------|
| ① | 发布 → applied「已应用」+ 回滚入口，回滚走 `config:rollback` 如实 | **PASS** | 真实链路造数：HTTP 建 Runtime → enroll（真实 WS 凭证）→ 建 v2 草稿 → `:validate` valid=true → `:publish` 200（affected=[runtime]）→ 假 Runtime 以真实协议 HELLO→WELCOME→CONFIG_FETCH(sha=317a6ba5…)→CONFIG_PREPARED(ack ok)→CONFIG_APPLIED(ack ok)；服务端复核 v2 `status=applied / apply_status=applied / applied_at=16:41:49Z`，runtime `desired==applied==v2`、`effective_sha256` 与版本 `body_sha256` 逐字一致。浏览器 `/config-publish`：v2 行状态列绿色「已应用」，操作列为「对比 / 回滚」（无发布/校验/编辑）。点「回滚」→ 对话框「目标版本」**已预选 v2（applied）**「v2 company-default（R4 审查…）」；选 Runtime + 填原因提交 → 网络 `POST /api/v1/runtimes/{id}/config:rollback → 202`、提示「回滚 Job 已创建」、v2 状态实时变「已回滚」且仍保留回滚入口 |
| ② | Runtime 列表/详情重建入口 → 高风险对话框 → 必填原因门控（Docker 未启用不执行，如实记录） | **PASS**（含限制） | 列表操作列「详情/注册凭证/重启/**重建**/删除」；点「重建」→ 对话框标题「确认执行：容器重建」+「高风险操作 · 不可逆影响」+ 影响说明「先排空在途任务…按原配置重建（保留数据卷）…健康检查失败时自动回滚原容器」+ 在途任务数 + 当前状态；原因空时确认按钮 `disabled=true`，填 26 字后 `disabled=false`。详情页「重建 Runtime」同规格对话框（原因空仍 disabled）。提交后真实后端受理：`已创建 1 个重建 Job，跳转跟踪` → Job 详情「容器重建 / 已受理，等待下发 / 排队」，服务端 `operations` 中该 op `status=queued`。**未实际重建容器**：本机无 Node/Docker API 通道（BUG-R4-003 环境限制），不声称容器被重建 |
| ③ | O-3 基于版本「已载入 vN」提示 | **PASS** | `/config-publish` → 新建配置版本 → 基于版本下拉（`v2 R4 审查…` / `v1 公司默认配置（自动初始化）`，无裸 id）→ 选 v1 → 出现绿色提示**逐字**：「已载入 v1 的配置 body（仅本地预填，可继续编辑；提交将创建新草稿）」，body 同步预填 v1 内容；`onCreateTemplateChange` 会先清 `baseVersionId` 再重载 options（切模板不残留旧 id） |
| ④ | 状态消费点同源核查（其他视图无「未知」回退残留） | **PASS** | `src/` 全量 grep：除 `ConfigPublishView`（已改 `isPublishedVersion`）外无 `status === 'published'` 的版本判定残留（`ProfileEditorView` 的 published 属 Profile artifact 语义，非配置版本）；状态列/对比下拉/回滚表/筛选下拉/`MemorySessionView` 全部走 `configVersionDisplay()`；无 `Record<枚举>` 直接索引越界；浏览器全站未出现「未知」标签，筛选下拉为 8 态（草稿/已校验/已发布/应用中/已应用/应用失败/已回滚/已停用） |
| ⑤ | mock 与契约一致 | **PASS**（1 处 MINOR 分叉） | `versionLifecycle()` 与后端 `config_service.version_lifecycle()` 判定逐字一致；`VERSION_LIFECYCLE_TRANSITIONS` 7 态迁移表逐字一致；回滚错误码改 `NO_LAST_GOOD(409)/VERSION_NOT_FOUND(404)/VERSION_NOT_PUBLISHED(409)` 与 `rollback_runtime` 一致；`OPERATION_TYPES`(8) / `ALLOWED_OPERATION_PARAMS`(6) 与 `operation_service.py` 逐字一致；`recreating`/`health_checking` 阶段名与 `node/supervisor.py` 常量一致；recreate 不拉镜像（无 `pulling`）与 `_recreate` 一致。分叉见 MINOR-3（mock 支持契约外的 `status` 查询参数） |
| ⑥ | 三门禁亲跑 | **PASS** | `npm run lint` → EXIT=0（零输出）；`npx vitest run` → 22 files / **441 passed (441)**，EXIT=0；`npm run build`（vue-tsc --noEmit + vite build）→ EXIT=0，`✓ built in 12.21s`；生产冒烟另跑 `vite build --mode production` EXIT=0 11.97s，`dist/build-meta.json` commit=`8172dd1…`、dirty=false |
| ⑦ | 既有配置旅程/审批/密钥不回归抽查 | **PASS** | 16 条前端路由真实导航（overview / config-publish / runtimes / runtimes/:id / nodes / providers / profiles / mcp / channels / memory-session / runner-policy / tests / operations / metrics-logs / users / secrets / audit-backup），`performance.getEntriesByType('resource')` 统计 **0 条 /api 4xx-5xx**；配置模板 CRU、建版本、校验、发布、回滚真实走通；审批（/channels）、密钥（/secrets）、审计（/audit-backup）页面正常渲染 |
| ⑧ | 新用例真的能挡住回归（变异实验） | **PASS** | 在 `mut/` 副本（不动真实仓库）逐个回退守卫：M1 把回滚/灰度入口改回 `row.status === 'published'`（2 处）→ `1 failed / 16 passed`，失败用例「applied 行操作列：对比/回滚可见」；M2 把 mock `versionOut` 改回 `return v`（不派生 lifecycle）→ `1 failed / 16 passed`，失败用例「GET /config-versions：wire status 按 version_lifecycle 派生」 |

## 详细问题列表

### 🔴 BLOCKER 问题

无。

### 🟡 MAJOR 问题

无。

### 🟢 MINOR 问题

#### 1. [src/components/OperationConfirmDialog.vue] recreate 的「优雅等待(秒)」对 Node 无实际效果
- 位置：第 124–128 行（本次新增 recreate 分支）
- 描述：`grace_period_seconds` 确实经 `control/plane.py:362` 下发到 Node，但 `node/supervisor.py` 的 `_recreate()`（以及既有的 `_restart()`）从不读取该参数——排空时长固定取节点配置 `self.config.drain_seconds`。用户输入 600 与实际行为无关，注释「随载荷转发 Node」虽属实但易被读成"生效"。
- 影响：操作者可能误以为已延长排空窗口，对"在途任务被中断"的风险评估失真（高风险操作用户预期偏差）。
- 修复建议：二选一——(a) 在 recreate/restart 对话框把该输入改为只读展示「排空时长由节点配置 drain_seconds 决定」；(b) 由 Node `_recreate/_restart` 真正消费 `grace_period_seconds`（`min(grace, drain_seconds)`）。属既有行为被 recreate 复用，故定级 MINOR。

#### 2. [src/views/OverviewView.vue] 「待发布版本（draft）」同源修复缺回归用例
- 位置：第 88–90 行（`pendingPublishes` 由 `apply_status === 'draft'`（恒 0 的字段误用）改为 `status === 'draft'`）
- 描述：修复本身正确且在浏览器实测有效（造一个草稿后卡片显示 `1`），但 `tests/` 中没有任何用例断言该卡片（`grep 待发布 tests/` 为空），17 个新用例未覆盖此处。
- 影响：后续重构可能再次把字段改错而不被测试发现。
- 修复建议：在 `tests/r4AppliedRecreate.test.ts`（或 Overview 既有用例）加一条：spy `configApi.versions.list` 返回含 draft + applied 的混合数据，断言卡片值为 draft 条数（同时覆盖"applied 不计入待发布"）。

#### 3. [src/mocks/handlers/config.ts] mock 接受契约外的 `status` 查询参数
- 位置：第 454–459 行（`const status = url.searchParams.get('status')` + `filter: (v) => ... || !status || v.status === status`，且 `v` 已是 `versionOut` 派生对象）
- 描述：后端 `GET /config-versions` 只支持 `template_id/page/page_size`（`console/api/routes/configs.py:212`），无 `status` 参数，并按 DB status 返回派生 lifecycle。mock 额外支持按派生状态过滤，且过滤语义与后端（无过滤）不同。
- 影响：Demo 模式下按状态过滤"看起来能用"，接真实后端时该参数被静默忽略（当前 UI 走内存过滤，未被调用，故风险低）。
- 修复建议：删除 mock 的 `status` 分支（与契约对齐），或在 `api/types.ts` 的契约注释中显式标注"仅 mock 支持"。

#### 4. [src/views/ConfigPublishView.vue] 回滚目标下拉未按 Runtime 作用域/模板收敛
- 位置：第 636–641 行（`openRollback` 内存过滤 `isPublishedVersion`）
- 描述：下拉列出全部模板的全部已发布版本（含其他模板版本），而 `rollback_runtime` 只校验目标 `status=='published'` 与所属层的合法性；跨模板/跨层选择会在提交时得到 409。
- 影响：可选项里混入必然失败的目标，操作者需先失败一次才知道；既有行为，本次仅把过滤条件放宽为 `isPublishedVersion`，未引入新风险。
- 修复建议：选定 `target_runtime_id` 后按该 Runtime 的 layer（global/group/runtime 模板）过滤 `rollbackVersions`，与后端可回滚集合对齐。

#### 5. [src/views/ConfigPublishView.vue] 状态筛选下拉含永不出现的 `retired`
- 位置：第 713 行（`v-for="(d, s) in CONFIG_VERSION_DISPLAY"`）
- 描述：`CONFIG_VERSION_DISPLAY` 现为 8 态，其中 `retired` 是 DB CHECK 保留终态，`version_lifecycle()` 不会产出，选择后必得空列表。
- 影响：轻微误导（用户以为"已停用"版本存在）。
- 修复建议：筛选下拉排除 `retired`（`Object.entries(...).filter(([s]) => s !== 'retired')`），或在 label 上标注「保留态」。

### ⚪ INFO

1. **会话一次性失效（环境/注入方式，非产品缺陷）**：冒烟中途浏览器注入的 `fa_session` 失效一次，`/auth/me` 401、随后重建 Job 的 POST 在 UI 上停在 loading；DB `fa_user_sessions` 中全部会话 `revoked_at=null`、`expires_at` 次日 00:4x，后端无 idle 超时逻辑；重新登录注入后 20+ 路由请求与写操作全部 200，未复现。与上一卡 R4 冒烟证据中「一次性瞬时 401」现象一致，按环境事件记录。
2. **vitest stderr 噪声**：`gate_vitest.log` 尾部有 3 条 jsdom `Error: connect ECONNREFUSED 127.0.0.1:3000`（某用例直连 3000 的 XHR 打印），不影响 441/441 与退出码 0。
3. **重建 Job 停 `queued` 的原因如实**：本次 Runtime 未绑定 Node（`node_id=null`）+ 本机无 Docker API，控制面无法下发；前端无「未绑定 Node」的前置提示，操作者只能在 Job 页看到"排队"。建议后续由后端/前端在 Runtime 详情标注"未绑定 Node 不可执行容器动作"（非本次修复范围）。
4. **`f67201b`/`8172dd1` 为证据与日志归档 commit**（16 件证据：截图 5 / wire 5 / 门禁 5 + README），本卡审查已独立重跑门禁与浏览器，未复述其结论。

## 亮点

- `isPublishedVersion()` 单一判定函数 + `PUBLISHED_LIFECYCLE_STATUSES` 常量，把"哪些派生态算已发布"收敛到一处，表格操作列/对比基线/回滚列表/灰度入口四处消费同一函数，避免再次分叉。
- `CONFIG_VERSION_TRANSITIONS` / `CONFIG_VERSION_DISPLAY` 与后端 `VERSION_LIFECYCLE_TRANSITIONS`、`version_lifecycle()` 逐字同源，并在 `types.ts` 注明 `[WIRE]` 出处，`Record<ConfigVersionStatus, …>` 由 TS 强制 8 态全覆盖。
- `configVersionDisplay()` 未知值原样回显（不再吞成「未知」），既保留安全查表又保留可观测性。
- mock 侧不是"补一个开关"式敷衍：`apply_status` 只在被 Runtime 应用后为 applied（与 `mark_applied/_refresh_version_status` 一致），`last_good` 不再被应用动作改写（M-06 同源），回滚补 `mark_rolled_back` 条件与三个错误码，操作类型/参数白名单逐字镜像 `operation_service.py`。
- 变异实验证实关键守卫有效（M1/M2 各自只让对应用例失败，其余 16 条仍通过），不是"写了测试但测不到"。
- O-3 除"提示"外还修了根因：切模板先清 `baseVersionId` 再重载 options，消除"下拉显示裸 id / 预填来源不明"。

## 总结

R4 三个缺陷（BUG-R4-001 applied 派生生命周期态同源、BUG-R4-004 重建入口、O-3 基线载入提示）在真实浏览器 + 真实后端链路上逐一复现并确认修复：发布后 applied 显示「已应用」且回滚入口可用、回滚真实走 `config:rollback` 并能把被回滚版本转为「已回滚」；列表/详情两处重建入口均进入高风险对话框且原因为空时确认按钮禁用；O-3 提示逐字可见。状态消费点无「未知」回退残留，mock 与后端契约除 1 处（契约外 `status` 参数）外逐字一致，三门禁一次全绿（441/441），16 条既有路由零 4xx/5xx。**无 BLOCKER / 无 MAJOR，判定通过**；5 项 MINOR 均为体验/守卫补强，不阻塞发布。限制如实：本机未启用 Docker/Node 通道，容器重建未真实执行，仅记录到"Job 已受理、排队"。
