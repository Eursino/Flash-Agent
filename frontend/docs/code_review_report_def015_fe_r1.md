# 前端代码审查报告 — FlashAgent Console Web · DEF-015 写审批 UI（R1）

## 基本信息

| 项 | 内容 |
|---|---|
| 项目 | FlashAgent Console Web 前端（Vue 3 + TS strict + Vite + Pinia + Element Plus） |
| 审查范围 | DEF-015 / WC-006 写审批控制面 UI：`d9dda27`（契约 81 paths + API 层 + hasGlobalPermission）、`fae92d2`（mock 五态镜像）、`729ca03`（ChannelApprovalsView + 路由 + ChannelView 入口 + 18 用例）、`53c2647`（chat_id 空串兜底 + 证据） |
| 审查对象 HEAD | `53c2647`（树干净，4 commit 未 push，`git status --short` 空） |
| 审查方式 | 只审查不修改；独立复跑三门禁、独立真机（真实 Console API over HTTP + 真实 Runtime）探针、真实浏览器 E2E、契约逐键核对 |
| 审查日期 | 2026-11-21（UTC） |
| 审查人 | frontend_reviewer（卡 t_83fa8e4b） |
| **审查结果** | **✅ 通过（approved = true）** |

## 审查汇总

- 🔴 BLOCKER：**0**
- 🟡 MAJOR：**0**
- 🟢 MINOR：**7**
- ℹ️ INFO：**4**

结论依据：契约逐键 0 diff；真实后端 55 项探针中 54 项与前端/ mock 声明一致（唯一 1 项为 mock 比真实后端更严格的镜像偏差，见 MINOR-01，生产路径无影响）；浏览器 E2E 8 个场景（列表/批准/拒绝/409 明示/陈旧行幂等重放/权限降级/离线 503/failed 重试）全部符合预期；三门禁一次全绿；生产包 50 chunk 0 MSW 命中。

## 核销表（声明 → 独立验证）

| # | 声明（修复日志/父卡） | 独立验证方法与证据 | 判定 |
|---|---|---|---|
| 1 | 契约 81 paths，sha256 `4302bb1e…` 与 R2 一致 | 自行 `sha256sum` 三副本：`docs/contracts/openapi.json`、`backend/…/docs/contracts/openapi.json` 均为 `4302bb1e967da37e3cf5a9bbd5242829d59ac1cbc106eee4bca3bf26fa5215dc`；`paths=81`、`path+method=107` | ✅ |
| 2 | 契约含 `GET /channels/{id}/approvals` 与 `POST /channels/{id}/approve` | 脚本枚举 spec：两路由存在，`/approvals` 只有 get、`/approve` 只有 post；`contract-routes.ts` 107/107 与 spec 完全一致（缺 0 / 多 0） | ✅ |
| 3 | 生成类型与契约逐键一致（含必填性/枚举） | `keycheck.py` 深比对 `ChannelApprovalOut`(13 键)、`ChannelApproveRequest`(4 键)、`ChannelApproveOut`(10 键)：键集/缺/多/必填性 **0 diff**；`status` 枚举五态逐字一致 | ✅ |
| 4 | API 层走统一封装（平铺分页信封，Query 边界同契约） | `channelsApi.approvals/approve` 分别走 `apiList`/`apiPost`；真机 `page_size=100 → 200`、`101/0 → 400`、`page=0 → 400`、`status=bogus → 400`，默认 `page_size=50` | ✅ |
| 5 | mock 五态种子 + 离线通道 + reverse + wire 13 键 | 复跑 `vitest run`（14 files/302 tests 全过）；真机对照：列表 `reverse` 最新在前、wire 字段集恰为 `approval_payload` 13 键（不含 `claimed`/`failed_error`/`channel_id`） | ✅ |
| 6 | mock 校验约束（status pattern / page≥1 / 1≤page_size≤100 / approval_id 1..64 非空白 / approved bool / timeout 1~600） | 真机 8 项 body 校验矩阵 + 5 项 Query 边界：`missing`/`string_too_short`/`value_error`/`string_too_long`/`greater_than_equal`/`less_than_equal`/`string_pattern_mismatch`/`int_parsing` 逐项命中；空白串文案「Value error, approval_id 不能为空白字符串」逐字一致；**但 `approved`/`timeout_seconds` 的类型宽松度 mock 比真机严格 → MINOR-01** | ⚠️ 部分 |
| 7 | 401/400/403 顺序：未登录先 401，参数校验先于权限 403 | 真机：匿名 + 非法 query/body → **401**（mock 一致）；`scopeadmin`（有 `channels:write` 码、无全局范围）+ 非法 body → **400**；+ 合法 body → **403**「需要全局范围权限: channels:write」（mock 同序） | ✅ |
| 8 | 权限文案逐字（`缺少权限: channels:read` / `需要全局范围权限: channels:write`） | 真机 tester → 403 `缺少权限: channels:read`；viewer/scopeadmin → 403 `需要全局范围权限: channels:write`；与 `resources.ts` 中 mock 文案常量逐字相同 | ✅ |
| 9 | 离线 503 文案逐字 | 真机 GET/POST `ch-offline` → 503 `CHANNEL_RUNTIME_OFFLINE`，message = `Runtime rt-offline 控制连接不可用，无法下发通道命令`（与 mock 拼装同形）；浏览器实测横幅显示同文案 + 重试按钮 | ✅ |
| 10 | 重复决定 409 明示 + details 携带 body | 真机：已拒绝再拒绝/再批准 → 409 `ALREADY_DECIDED`，`details.status=already_decided`；浏览器：陈旧行批准已拒绝项 → toast **`[ALREADY_DECIDED] 该审批已被决策，本次未改变状态`**（warning 样式）并自动刷新 | ✅ |
| 11 | 已执行再批准 → 200 `already_executed` 幂等不重放 | 真机：approve 后 runner 调用数 +1，重复 approve 返回 200 `already_executed` 且 runner 计数不变；浏览器：陈旧行批准已执行项 → info toast「该审批此前已执行，本次未重复执行」 | ✅ |
| 12 | MAJOR-01：runner 失败 → failed（claim 释放）→ 可重试 | 真机：runner 抛错 → 502 `COMMAND_REJECTED`，列表派生 `failed`、`executed=false`，failed 项拒绝 → 409，修好后再次批准 → 200 `executed`；`no_runner` → 503 `APPROVAL_RUNNER_UNAVAILABLE` 且派生 `failed` 可重试 | ✅ |
| 13 | `decided_by` 服务端取登录用户名（body 冒名不采信） | 真机 body 传 `decided_by: "impostor"` → 返回 `approval.decided_by = "admin"`，落盘同为 `admin` | ✅ |
| 14 | 审计成功/失败均留痕 | 真机 `GET /audit-events?action=channel.approve` = 12 条，`outcome ∈ {success, failure}`，每条含 `channel_id` + `approval_id` | ✅ |
| 15 | 落盘对账（Runtime ApprovalStore） | 真机读 `state/ch-ch-main/wecom_approvals.json`：`executed=true`、`decided_by=admin`、存储 `status=approved`（派生状态由 executed 推导，与契约描述一致） | ✅ |
| 16 | chat_id 空串兜底显示 user_id（单聊真实行为） | 真机单聊项 `chat_id == ""`（确属真实后端行为）；浏览器「会话」列显示 `ZhuJun` + `single` 标签，确认对话框同样兜底 | ✅ |
| 17 | 三门禁一次全绿 | 亲跑：`npm run build` **exit=0**（vue-tsc + vite，12.96s）、`npx vitest run` **302/302（14 files）**、`npm run lint` **exit=0 零输出**（输出重定向文件后读摘要） | ✅ |
| 18 | 生产包无 MSW | 新构建 dist 50 个 JS chunk：`find -name '*mockServiceWorker*'` = 0、`grep -ril mockserviceworker` = 0、`grep -ril msw` = 0 | ✅ |
| 19 | 「18 用例全路径」 | 18 个用例存在且全过，但**全部驱动 MSW handlers + api client，未 import `ChannelApprovalsView.vue`**：视图层 0 组件用例 → MINOR-03（修复日志「UI 逻辑由 18 项 vitest 用例覆盖」表述不准确） | ⚠️ 部分 |
| 20 | 4 commit、树干净、未 push | `git log` 4 个 DEF-015 commit 齐全；`git status --short` 空；`git branch -vv` 无上游推送 | ✅ |

## 详细问题列表

### 🟢 MINOR

#### 1. [src/mocks/handlers/resources.ts:206-249] mock 的 pydantic 校验比真实后端严格（lax 模式未镜像）
- **位置**：`validateApproveBody`（`approved` 布尔判定、`timeout_seconds` 数值判定）与注释「JSON 模式不做字符串强转」
- **描述**：真实后端（FastAPI + pydantic v2 非严格模式）会对 body 做宽松转换，实测（真机 HTTP）：
  | body | 真实后端 | mock |
  |---|---|---|
  | `approved: "true"` / `1` / `"yes"` | 通过校验（→ 404 或执行） | **400 bool_type** |
  | `timeout_seconds: "10"` | 通过校验 | **400 float_type** |
  | `approval_id: 123` | 400 `string_type` | 400 `string_type`（一致） |
  | body 为字符串/数组 | 400 `model_attributes_type` | 400 `dict_type`（code 一致，type 文案不同 → INFO-04） |
  mock 注释「JSON 模式不做字符串强转」与事实不符；`tests/channelApprovals.test.ts` 的 `bool_type` 断言因此断言了一个**真实后端不存在**的行为。
- **影响**：仅 mock/演示/单测路径（生产路径 `approved` 恒为布尔，无影响）；风险是后续开发者按 mock 行为写集成测试会在真机回归中误判。
- **修复建议**：mock 放宽为「布尔/数字 lax 转换」语义（`'true'|'1'|'yes'|1 → true`），或把注释与 `bool_type` 用例改为「mock 有意严格于后端」并注明理由；同时把 `dict_type` 改成 `model_attributes_type` 与真机对齐。

#### 2. [src/views/ChannelApprovalsView.vue:269] 状态筛选选「全部状态」后控件显示占位符「请选择」
- **位置**：`<el-option label="全部状态" value="" />` 与 `v-model="statusFilter"`
- **描述**：浏览器实测（真实后端 + 生产构建）：选中「全部状态」后，列表正确显示「共 5 条」（筛选生效），但筛选框文本变为灰色「请选择」，输入值为空串——Element Plus 把空串视为未选中，`label` 不显示。刷新后同样如此。
- **影响**：用户无法从控件得知当前处于「全部状态」，与「未选择」不可区分；纯展示/可用性问题，不影响请求参数正确性。
- **修复建议**：用哨兵值区分，例如 `statusFilter = 'all'`（`display` 时映射为不传 status），或给 `el-select` 增加 `placeholder="全部状态"` 并外加「当前：全部状态」文案。

#### 3. [tests/] 交付主体（视图）无组件级用例，18 用例只覆盖 handlers + client
- **位置**：`tests/channelApprovals.test.ts`（18 用例）vs `src/views/ChannelApprovalsView.vue`（381 行视图逻辑）
- **描述**：`grep -rln "ChannelApprovalsView" tests src` 仅命中 `src/router/index.ts` 与 `src/views/ChannelView.vue` —— 没有任何用例渲染该视图。视图内自有的分支（`canDecide` 降级、`decide()` 的 409/503/404/其它分支、`decidingId` 防重入、chat_id 兜底、分页回退）无自动化覆盖；`docs/repair_log_frontend_20261121_def015_ui.md` §7 写「UI 逻辑由 18 项 vitest 用例覆盖」表述不准确。
- **影响**：视图回归只能靠人工走查；本轮我以浏览器 E2E 补证（8 场景全过），但机制上仍缺护栏。
- **修复建议**：补 3~4 个 `@vue/test-utils` 视图用例（挂载 + MSW）：① scopeadmin 只读降级（`perm-alert` + 按钮 disabled）；② 批准成功 toast + 列表刷新；③ 409 警告并刷新；④ 空 chat_id 显示 user_id。修复日志同步更正表述。

#### 4. [src/views/ChannelView.vue:387-390] 「审批」入口未按 `channels:read` 门控
- **位置**：操作列新增 `<el-button data-test="approvals-btn">审批</el-button>`；审批路由 `meta.permission = 'channels:read'`
- **描述**：ChannelView 路由要求 `configs:read`，审批路由要求 `channels:read`。`tester` 角色有 `configs:read`、无 `channels:read`（后端矩阵实证），因此能看到「审批」按钮，点击后被 `beforeEach` 重定向到 `/403`。
- **影响**：权限降级体验不连续（可见入口 → 整页 403）；服务端权威未破（无越权）。
- **修复建议**：入口按钮加 `v-if="hasPermission(auth.user, 'channels:read')"`（与列表页其它按钮一致），或点击前判断并提示。

#### 5. [src/views/ChannelApprovalsView.vue:60-75,283-284] 在最后一页决策掉最后一条后停留在空页
- **位置**：`decide()` 成功后 `await load()`；`load()` 不校正 `query.page`
- **描述**：若当前在第 2 页且该页仅 1 条待办，批准成功后刷新仍请求 `page=2`，表格为空但 `total` 已减 1，空态文案会显示「暂无待审批的写任务」，而第 1 页仍有数据。
- **影响**：用户误以为已无待办（需手动翻页）；数据正确性无误。
- **修复建议**：`load()` 返回后若 `rows.length === 0 && query.page > 1 && total > 0` 则 `query.page -= 1` 并重载。

#### 6. [src/views/ChannelApprovalsView.vue:143-148] 决策返回 503 时同时呈现「错误横幅 + 陈旧表格」
- **位置**：`catch` 中 `listError.value = {...}` 但不清空 `rows`
- **描述**：批准/拒绝遇到 503（Runtime 离线 / runner 不可用）时，页面顶部出现 503 明示横幅，但下方表格仍显示上一次加载的行（含刚点过的那条 pending），两处信息互相矛盾且不刷新。
- **影响**：可能让用户以为决策仍可重试成功（实际 Runtime 不可用）；无数据错误。
- **修复建议**：503 分支同时 `rows.value = []`（或统一走 `load()` 让列表自行返回 503），保持单一错误态。

#### 7. [src/utils/permissions.ts:70-74] `hasGlobalPermission(grants=[])` 返回 `true`（fail-open），与后端相反
- **位置**：`if (grants.length === 0) return true`
- **描述**：后端 `Principal.has_global_permission` 只遍历 `grants`，空 grants → `False`（403）。前端对空 grants fail-open，即「无授权即全授权」。当前真实用户由 `load_principal` 从 `fa_user_roles` 逐条生成 grants，**空 grants 不可达**（无角色用户同时无 `channels:read`，路由守卫已挡）；但契约把 `grants` 标为带默认值的可选项，若后端将来省略该字段，UI 会启用批准按钮而服务端 403。
- **影响**：当前不可触发（我已在真机验证 scopeadmin 降级正确）；属防御性缺陷方向（fail-open 与后端 fail-closed 相反）。
- **修复建议**：改为 `if (grants.length === 0) return false`（或显式区分「字段缺失」与「空数组」）；若与既有 `hasRuntimeScope` 约定保持一致，则在注释中写明「仅 UI 提示，服务端 403 兜底」。

### ℹ️ INFO

#### 1. mock 的 503 判定依据是 DB `runtime.status`，真实后端依据 `hub.is_online` 控制连接
`resolveApprovalRuntime` / `approvalOfflineGuard` 用 `runtimes[].status ∈ {online, degraded}` 近似；真实后端 `_dispatch_channel_command` 用 `hub.is_online("runtime", target)`。mock 无 hub，无法表达「DB 显示 online 但控制连接已断」的组合。演示无影响，真机缺陷须靠真机探针（本轮已覆盖离线通道 503）。

#### 2. 「已批准（approved）」筛选项在真实后端几乎恒为空
`approved` 是 `decide()` 与 `claim()/mark_executed()` 之间的瞬时存储态；控制面请求是同步下发+ACK，列表几乎不可能观测到 `approved`（也不存在 claimed 的长期占位，MAJOR-01 已保证失败即释放）。保留该项不影响正确性，仅提示运维可用性低。

#### 3. 契约/类型对 `approved` 的 wire 严格性无声明
契约 `approved: boolean`，真机 lax 接受字符串/整数（见 MINOR-01）。前端始终发送布尔（`decide(row, true/false)`），自身无风险；仅记录契约侧未锁死。

#### 4. body 非对象时 pydantic 的 `type` 文案不同
真机 `model_attributes_type` vs mock `dict_type`（HTTP 400 + `VALIDATION_ERROR` 一致，仅 `details.fields[].type` 不同）。前端不解析该字段，无影响。

## 独立验证证据（可复现）

1. **契约逐键**：`keycheck.py` → 三 schema 键集/必填性/枚举 0 diff；`contract-routes.ts` 107/107；sha256 `4302bb1e…`。
2. **真实后端探针（over HTTP）**：`def015_probe.py`（uvicorn 真实端口 18015 + 真 SQLite 迁移 + 真登录/CSRF × 真实 Runtime `CHANNEL_COMMAND`→`ChannelManager`→`WeComChannel`→`ApprovalStore`）：**55 项 / 54 PASS / 1 差异项**（差异项即 MINOR-01，属预期发现）。覆盖 401/403/CSRF/信封/字段集/reverse/分页/Query·Body 校验/批准·拒绝·重放·终态/404 不越权/runtime 归属 409/离线 503/MAJOR-01 failed→重试/no_runner 503/审计/落盘对账。顺序项另测：匿名 401 先于 400、400 先于 403。
3. **浏览器 E2E（生产构建 + 同源反代真实后端，非 MSW）**：登录会话由后端真实登录取得后注入 Cookie（不在页面输入密码）。8 个场景实测：① 列表 2 条 pending，会话列单聊显示 `ZhuJun`（chat_id 空串兜底）；② 批准 → 「审批通过，任务已执行（只执行一次）」success toast，行消失、计数 2→1；③ 陈旧行批准「已执行」项 → info toast「该审批此前已执行，本次未重复执行」；④ 陈旧行批准「已拒绝」项 → warning toast **`[ALREADY_DECIDED] …`** 并自动刷新（2→1）；⑤ scopeadmin（runtime 作用域 system_admin，服务端 `permissions` 含 channels:write）→ `perm-alert` 只读提示 + 批准/拒绝按钮 `is-disabled`，列表仍可读；⑥ 离线通道 → `[CHANNEL_RUNTIME_OFFLINE] Runtime rt-offline 控制连接不可用…` + 重试按钮 + 0 行；⑦ 全部状态视图（5 条）状态标签 待审批/已执行/已拒绝 正确，终态行操作列显示「终态」；⑧ failed 行标签「执行失败」只给「重试批准」→ 确认「确认重试批准该写任务？」→ success toast + 该行离开 failed 视图。
4. **三门禁（亲跑，输出重定向文件后读摘要）**：`build.log` exit=0（12.96s）、`vitest.log` 14 files / 302 tests 全过、`lint.log` exit=0 且零输出。
5. **生产无 MSW**：见 `no_msw_check.txt`（50 chunk / 0 命中）。

## 亮点

- 契约同源闭环做得扎实：`contract-routes.ts` 107 条由脚本从 `openapi.json` 生成，并在 `contract.ts` 里做**编译期**双向集合断言，`vue-tsc` 门禁即是契约漂移门禁；本轮 107/107 复核为 0 漂移。
- mock 镜像的「派生状态」语义（executed > failed > 存储状态）、wire 字段集裁剪（不暴露 `claimed`/`failed_error`/`channel_id`）、`reverse` 最新在前、400 先于 403 的顺序，均与真机逐项一致（真机探针逐条对照）。
- 错误明示到位：409 `ALREADY_DECIDED`、404 `APPROVAL_NOT_FOUND`、503 双码、403 双文案都带 `[code] message` 呈现，且 409/404 后自动刷新保持状态一致；浏览器实测与预期完全相符。
- MAJOR-01 语义在 UI 层完整落地：`failed` 行只给「重试批准」不给「拒绝」，tooltip 解释「领取权已释放，可重试（只执行一次）」，`重试批准` 文案随状态切换，实测重试成功。
- 权限降级双重保险：UI 用 `grants` 的 `scope_type=global` 判定（不是只看权限码），真机 `require_global` 403 兜底；我构造了「system_admin 角色但 runtime 作用域」的账号实测，UI 只读、服务端 403，两侧一致。

## 总结

DEF-015 写审批 UI 的**功能正确性与契约一致性达到可发布水平**：0 BLOCKER / 0 MAJOR，7 个 MINOR 均为可用性、mock 保真度与测试覆盖面问题，不阻塞发布；1 个真机差异项（MINOR-01）仅在 mock/单测路径，生产无影响。

建议的后续小步（非阻塞）：M-2（筛选项显示）与 M-6（503 陈旧行）各 1 行级修复；补 3~4 个视图组件用例并把修复日志「UI 逻辑由 18 项 vitest 覆盖」更正为「API/镜像层 18 项 + 视图层浏览器走查」；M-1 建议连同后端一起定义「mock 严格度」策略，避免后续按 mock 断言真机行为。

---
审查人：frontend_reviewer ｜ 卡：t_83fa8e4b ｜ 结论：**approved = true**
