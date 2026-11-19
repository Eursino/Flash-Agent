# FlashAgent Console Web 前端代码审查报告（第 1 轮）

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 项目 | FlashAgent Console Web（Vue 3 + TS strict + Vite + Pinia + Vue Router + Element Plus + MSW + vitest） |
| 仓库 | `/opt/data/projects/flash-agent/frontend/flash-agent-frontend`（main 分支） |
| 审查范围 | `8648a4e`（主体检查点）→ `2903bc6`（最新），共 10 个提交；`src/**` 全部 74 个文件（32 个 .vue / 42 个 .ts，约 15.6k 行） |
| 对照文档 | `docs/requirements.md` §6/§7、`docs/contracts/openapi.json`（实际 26 个 path：24 个 `/api/v1/*` + `/health` + `/ready`）、**后端实现 `backend/flash-agent-backend/console/api/**`（作为运行期权威契约）** |
| 审查日期 | 2026-11-19 |
| 审查方式 | 只读代码审查 + 独立复跑（build / vitest / vue-tsc 双版本对照）+ 契约逐端点比对，未修改任何业务代码 |
| 审查结论 | ❌ **不通过（approved=false）** |

> 说明：`openapi.json` 只覆盖 24 个 `/api/v1/*` 端点，而后端实际已实现约 80 个路由。为避免“文档滞后”掩盖真实缺陷，本报告同时以后端实现代码（`console/api/routes/*.py`、`console/api/schemas.py`、`console/api/responses.py`）为契约基准，并逐条标注差异来源。

---

## 2. 独立复跑结果（真实输出）

### 2.1 `npm run build`（vue-tsc 2.2.12 + vite build）

```
$ cd frontend/flash-agent-frontend && npm run build
dist/assets/element-plus-BkT02ruZ.js   1,074.24 kB │ gzip: 338.64 kB
dist/assets/browser-ByZxLQi3.js          343.38 kB │ gzip: 109.55 kB
✓ built in 13.08s
BUILD_EXIT=0
```

✅ **通过**。观察点：
- `vue-tsc --noEmit` 无输出（通过）；
- 生产包中出现 `browser-*.js`（343 KB，MSW 代码）与单一 `element-plus` chunk（1.07 MB），见 CRITICAL-01 / MINOR-06。

### 2.2 `npx vitest run`

```
$ npx vitest run
 Test Files  8 passed (8)
      Tests  159 passed (159)
   Duration  5.57s
TEST_EXIT=0
```

✅ **通过**，与开发方声明一致（159/159）。但 8 个测试文件全部是**纯函数/纯逻辑单测**（`apiClient/diff/jobWatch/permissions/routerGuard/sanitize/stateMachine/validation`），**没有任何视图/组件级测试，也没有对 `src/api` 路径与后端契约的断言**（详见 MAJOR-03、MAJOR-14）。

### 2.3 vue-tsc 降级核查（重点项）

审查方在仓库外临时目录安装 `vue-tsc@3.0.0 + typescript@5.9.2`，对同一份代码分别执行：

| 代码版本 | vue-tsc 2.2.12（当前锁定） | vue-tsc 3.0.0 |
|---|---|---|
| 当前 HEAD `2903bc6` | ✅ 0 error | ✅ **0 error**（实测 `VUETSC3_EXIT=0`，无任何输出） |
| 父提交 `0a50e38` | ❌ 20 error（真实类型错误：`CreateUserRequest` 缺 `password`、`RunnerPolicy` 无 `max_tool_result_bytes`、`ConfigVersionStatus` 未导入等） | ❌ 23 error（含 2.2.12 **漏报**的 `AuditBackupView.vue(51,32)`、`ConfigPublishView.vue(59,51)`） |

结论：**`defe054` 的“3.0 codegen 幻影错误”不成立**。3.0 在父提交报出的差异项是**真实错误**（2.2.12 反而漏报），而在修复后的当前代码上 3.0 报 0 错误——降级既无必要，还降低了类型检查严格度。详见 MAJOR-01。

### 2.4 `npm run lint`

```
$ npm run lint
Oops! Something went wrong! :(  ESLint 9.39.4
ESLint couldn't find an eslint.config.(js|mjs|cjs) file.
LINT_EXIT=2
```

❌ **失败**：`package.json` 声明了 `lint` 脚本与 eslint 依赖，但仓库中不存在任何 ESLint 配置文件（`.eslintrc*` / `eslint.config.*`），lint 门禁实际不可用（MAJOR-02）。

### 2.5 其他核查
- `.env` 未被 git 跟踪（`.gitignore` 覆盖），`.env.example` 中口令为占位 `***`，**未发现真实密钥入库**。
- 未发现 `ts-ignore` / `ts-expect-error` / `ts-nocheck`；`any` 相关写法 2 处（均为 `body as any`），无 `any` 滥用。
- 全部 18 个业务页面均存在且为路由懒加载（`() => import(...)`）。

---

## 3. 总体结论

**approved = false（FAIL）**

页面骨架、交互动线、三层状态、Diff、表单校验、Job 跟踪等**前端工程质量偏中上**；但**与后端（及 openapi.json）的契约存在系统性偏差**：列表信封、登录/会话态、运维操作/Secret/用户/测试的写请求体、6 类冒号风格路径全部不匹配。这些缺陷在 MSW Mock 下被“按前端期望写的 mock”掩盖，一旦接真实后端，**几乎每个列表页与大部分写操作都会失败**。因此本轮不通过，需按 §4 清单修复后复审。

### 3.1 必须修复项清单（发布阻塞）

| # | 问题 | 关键位置 |
|---|---|---|
| 1 | 列表接口信封解包错误（`data` 解包 vs 后端平铺 `PageEnvelope`） | `src/api/client.ts:87-89` |
| 2 | 登录/`auth/me` 用户与权限形状不匹配（`permissions` 在 `user` 内、`roles` 为字符串数组） | `src/stores/auth.ts:35-56` |
| 3 | CSRF token 刷新页面后丢失（`me` 无 `csrf_token`，也未读 `csrf` Cookie）→ 写操作 403 | `src/stores/auth.ts:40`、`src/api/client.ts:59-65` |
| 4 | 运维操作请求体 `type` vs `operation_type/params` → 422 | `src/views/RuntimeDetailView.vue:82-90`、`src/api/types.ts:762` |
| 5 | 冒号路径风格与后端不符（`:validate/:publish/:rotate/:discover-tools/:cancel/:restore/:test-connection`）→ 404 | `src/api/modules/*.ts` |
| 6 | Secret 创建/轮换字段 `secret_value` vs 后端 `value` → 422 | `src/api/types.ts:462-470` |
| 7 | 用户创建/角色编辑负载不匹配 → 422 / 静默丢失 | `src/views/UsersView.vue:71-78,116-119` |
| 8 | `/overview` 聚合端点不存在且无降级 → 总览页不可用 | `src/api/modules/overview.ts:19`、`OverviewView.vue:19` |
| 9 | Channel 列表无条件枚举查表 → 空指针白屏 | `src/views/ChannelView.vue:244-245` |
| 10 | 测试发起缺 `Idempotency-Key` → 后端 400 | `src/views/TestCenterView.vue:98`、`tests.ts:9` |

---

## 4. 契约一致性核对（结论表）

以“前端实际发出的方法 + 路径 + 请求体 + 期望响应”对后端实现逐项比对：

| 前端调用（模块/位置） | 后端实际 | 结果 |
|---|---|---|
| `GET /runtimes`、`/nodes`、`/config-*`、`/users`、`/audit-events`、`/backups` 等所有 list | `PageEnvelope` 平铺 `{items,total,page,page_size,request_id}`（`responses.py:18-32`） | ❌ 前端按 `{data:{items...}}` 解包 → 全站列表不可用 |
| `POST /auth/login` | `{data:{user:MeOut, csrf_token, expires_at}}`，权限在 `user.permissions`，`user.roles: string[]` | ❌ 前端取顶层 `res.permissions`、`user.roles[].role` |
| `GET /auth/me` | `MeOut`（无 `csrf_token`） | ❌ 刷新后 CSRF 为空 |
| `POST /auth/change-password` | 后端无此路由（仅 `PATCH /users/{id}` 带 `password`） | ❌ 404（UI-01 密码更新不可用） |
| `GET /secrets` | `SecretOut{fingerprint,configured,value?}`（无 `masked_value`/`bindings`） | ❌ 掩码列空白、绑定区块不显示 |
| `POST /secrets` `{name,secret_value}` | `SecretCreate{name,value}` | ❌ 422 |
| `POST /secrets/{id}:rotate` `{secret_value}` | `POST /secrets/{id}/rotate` `{value}` | ❌ 404 + 字段名 |
| `POST /runtimes/{id}/operations` `{type,reason,...}` | `OperationCreate{operation_type, params}` + 必须 `Idempotency-Key` | ❌ 422（重启/重建/升级全挂） |
| `GET /operations`（列表） | 不存在（仅 `GET /operations/{id}`） | ❌ 404（运维中心列表/详情历史） |
| `POST /config-versions/{id}:validate` | `POST /config-versions/{id}/validate` → `{valid, errors:string[]}` | ❌ 404；且响应形状不符 |
| `POST /config-versions/{id}:publish` | `POST /config-versions/{id}/publish` → `{version, affected_runtime_ids}` | ❌ 404；且无 `operation_id/target_count/change_type` |
| `POST /config-versions/{id}:preview` | 不存在（前端 [EXT]） | ❌ 404 |
| `PATCH /config-versions/{id}`（保存草稿） | 不存在 | ❌ 404（UI-08 保存草稿不可用） |
| `DELETE /config-versions/{id}` | 不存在 | ❌ 404 |
| `GET/PUT/DELETE /runner-policy/*` | 不存在 | ❌ UI-12 全部不可用 |
| `POST /provider-presets/{id}:test-connection` | 不存在 | ❌ UI-07 连接测试不可用 |
| `POST /mcp-servers/{id}:discover-tools` | `POST /mcp-servers/{id}/discover` | ❌ 404 |
| `POST /mcp-servers/{id}/tools/{name}:test` | 不存在 | ❌ 404 |
| `POST /profiles/{id}/artifacts/{aid}:publish` | 不存在（`ArtifactOut` 也无 `status`） | ❌ 404；草稿/线上区分无数据支撑 |
| `GET /tests`、`POST /tests/{id}:cancel` | 仅 `GET /runtimes/{id}/tests`、`GET /tests/{id}` | ❌ 404（测试历史列表/取消） |
| `GET /runtimes/{id}/logs` | 不存在 | ❌ UI-16 日志不可用 |
| `GET /runtimes/{id}/metrics` | `PageEnvelope[MetricOut]`（`{items,...}`），无 `samples/bucket_minutes/sampling_note` | ❌ 形状不符（UI-16 指标） |
| `POST /backups/{id}:restore` | 仅 `GET /backups/{id}/verify` | ❌ 404（UI-18 恢复演练） |
| `GET /overview` | 不存在 | ❌ 404（UI-02） |
| `POST /users` `{roles:[{role,scope_type,scope_id}]}` | `UserCreate{roles: string[], scope_type, scope_id}` | ❌ 422 |
| `PATCH /users/{id}` `{roles, reset_password}` | `UserPatch{display_name,password,status}` | ❌ 角色静默丢失、密码字段名错误 |
| `GET /users` | `UserOut` **无 roles/grants** 字段 | ❌ UI-17 角色列无数据 |
| `GET /runtimes/{id}` | `RuntimeOut` 无 `group_ids/tags/capabilities/components/in_flight_tasks/effective_config_sha256` | ❌ UI-03 标签筛选、UI-04 能力/组件、重启确认在途数失真 |
| `GET /nodes` | `NodeOut` 无 `docker_version/containers/capacity/capabilities` | ❌ UI-06 必要元素（Docker/容器/容量）无数据 |
| `POST /runtimes/{id}/tests` | 需 `Idempotency-Key`；`TestCreate.tool_policy` 仅 `mock_write_tools|read_only`、`timeout_seconds ≤ 300` | ❌ 400/422（前端工具策略含 `deny_write`、超时上限 600） |
| `GET /audit-events` | `AuditEventOut` 无 `actor_name/target_name/detail/before_sha256/after_sha256`；但有 `GET /audit-events/export` | ❌ UI-18 变更对比无数据；导出能力未实现 |
| `POST /runtimes/{id}/enrollment` | ✅ 一致（`EnrollmentOut`） | ✅（前端多 `deployment_command` 扩展字段，可接受） |
| 统一错误信封 `{error:{code,message,details},request_id}` | ✅ 一致（`errors.py`，含 422 转换） | ✅ |
| `Idempotency-Key` / `If-Match` 头 | 运维操作 ✅ 带；测试 ❌ 未带；`If-Match` 仅用于后端不存在的 PATCH 且 `etag` 字段缺失 | ⚠ 部分 |
| 散落硬编码 API 字符串 | `src/api/modules/*` 集中管理，视图内无硬编码 API | ✅ |

> 根因：`src/api/generated/openapi.d.ts` 虽已生成（24 个 `/api/v1` path），但**全仓库零引用**（`grep -r "openapi" src` 仅命中注释），`src/api/types.ts` 为手写基线，且 MSW mock 按手写类型实现，形成“自证闭环”。

---

## 5. 问题清单

### 🔴 BLOCKER（10）

#### B-01 列表接口信封解包错误，全站列表页对真实后端必然崩溃
- 位置：`src/api/client.ts:87-89`（`unwrap` 统一取 `envelope.data`）、`src/api/types.ts:35-40`（`Page<T>`）、`src/api/modules/*.ts` 所有 `list()`
- 描述：后端 `responses.page()` 与 `openapi.json` 的 `PageEnvelope_*` 均为**平铺** `{items,total,page,page_size,request_id}`，没有 `data` 字段。前端所有分页接口都用 `apiGet<Page<T>>` → `unwrap(envelope.data)` → 返回 `undefined`，视图 `.items` 立即抛 `TypeError`（`useAsyncData` 的 `emptyCheck` 同样会解引用 `p.items`）。
- 影响：UI-02/03/06/07/08/09/10/13/14/15/17/18 的列表与分页全部不可用；只有 Mock 返回 `{data:{items...}}` 才通过（`src/mocks/handlers/resources.ts` 使用 `ok(paginate(...))`）。
- 修复建议：新增 `apiGetPage<T>()`，直接返回 `{items,total,page,page_size}`（不解 `data`），并让所有 `list()` 改用它；或后端统一为 `data` 信封（需契约评审决定，**前端不应单方面假定**）。补一条针对真实 `PageEnvelope` 形状的单测。

#### B-02 登录/会话用户与权限形状不匹配，登录后权限判定即崩
- 位置：`src/stores/auth.ts:49-56`（`this.permissions = res.permissions`）、`src/stores/auth.ts:35-44`、`src/api/types.ts:82-102`（`AuthMe`/`LoginResult`/`User`）
- 描述：后端 `LoginOut{user:MeOut, csrf_token, expires_at}`，`MeOut.permissions` 在 **user 内部**；`MeOut.roles: string[]`、`grants: GrantOut[]`。前端期望顶层 `permissions` 与 `user.roles: UserRoleBinding[]`。实际 `res.permissions === undefined`，随后 `router.beforeEach` 调 `auth.hasPermission()` → `this.permissions.includes` 抛 `TypeError`，或菜单全空；`roleText`/`roleLabel` 对字符串 `.map(r => r.role)` 得到 `undefined`。
- 修复建议：按 `MeOut` 改造类型（`roles: string[]` + `grants`），`login()` 改为 `this.user = res.user; this.permissions = res.user.permissions`；或登录后立即 `await fetchMe()` 统一走一条路径；Mock 必须同步改成后端形状（禁止为迁就前端改契约）。

#### B-03 CSRF token 在刷新页面后丢失，所有写操作 403
- 位置：`src/stores/auth.ts:40`（`setCsrfToken(me.csrf_token ?? null)`）、`src/api/client.ts:59-65`
- 描述：后端 `GET /auth/me` 返回 `MeOut`，**不含 `csrf_token`**；后端把 CSRF 写入**非 HttpOnly** 的 csrf Cookie（`responses.py:53-60`，double-submit），且中间件对所有非安全方法校验 `X-CSRF-Token`（`middleware.py:87-88`）。前端只从 `me.csrf_token` 取值、从不读 Cookie → 刷新（F5）后 `csrfToken=null` → 一切写操作被后端拒绝。
- 修复建议：优先读取 `document.cookie` 中的 csrf cookie（名称与后端配置一致），登录响应亦可用；`me` 缺该字段时不得把 token 清空。

#### B-04 运维操作请求体字段不匹配，重启/重建/升级全部 422
- 位置：`src/views/RuntimeDetailView.vue:82-90`、`src/views/NodeListView.vue:94`、`src/views/RuntimeListView.vue:112`、`src/api/types.ts:762-769`
- 描述：后端 `OperationCreate{operation_type, params}`（`schemas.py:300-304`），前端发送 `{type, reason, grace_period_seconds, require_healthy_after, image_version}` → Pydantic 缺必填 `operation_type` → 422。`reason`/`grace_period_seconds` 等应放进 `params`。
- 修复建议：`CreateOperationRequest` 改为 `{operation_type, params:{reason, grace_period_seconds, require_healthy_after, image_version}}`；同步更新 Mock 与 `Operation` 类型。

#### B-05 冒号风格路径与后端不一致，6 类端点 404
- 位置：`src/api/modules/config.ts:35,37,39`、`secrets.ts:10`、`mcp.ts:20-21`、`tests.ts:11`、`audit.ts:10`、`providers.ts:23`
- 描述：前端用 `:validate/:publish/:preview/:rotate/:discover-tools/:cancel/:restore/:test-connection`，后端仅 `config:diff/config:apply/config:rollback` 使用冒号风格，其余为 `/validate`、`/publish`、`/rotate`、`/discover`（`routes/configs.py:184,205`、`routes/resources.py:351`、`routes/ops.py` 等）。
- 修复建议：按后端/router 实际注册路径逐一改正；建议由 `openapi-typescript` 生成的 `paths` 类型约束 URL 字面量，编译期即可发现。

#### B-06 Secret 创建/轮换请求体字段名错误
- 位置：`src/api/types.ts:462-470`（`secret_value`）、`src/api/modules/secrets.ts:8-10`、`src/views/SecretsView.vue:67,103`
- 描述：后端 `SecretCreate{name,value}`、`SecretRotate{value}`（`schemas.py:568-574`），前端发 `secret_value` → 422。叠加 B-05，轮换路径也错。
- 修复建议：前端字段改 `value`，并在提交前禁止写入日志/审计（当前实现无泄漏，保持）。

#### B-07 用户创建/角色编辑负载不匹配（UI-17 服务端二次授权失效）
- 位置：`src/views/UsersView.vue:71-78`（create 传 `roles` 对象数组）、`:116-119`（edit 传 `roles`）、`src/api/types.ts:109-122`
- 描述：后端 `UserCreate{username,password,display_name,roles:string[],scope_type,scope_id}`、`UserPatch{display_name,password,status}`。前端创建发对象数组 + 缺 `scope_type/scope_id` → 422；编辑发 `roles` → 被 Pydantic 忽略（**静默失效，用户以为已授权**），`reset_password` 字段名亦错（应为 `password`）。另 `UserOut` 无 `roles/grants`，列表角色列无数据。
- 修复建议：前端按 `roles: string[]` + 单一 `scope_type/scope_id` 提交（或推动后端支持绑定数组，二选一并写进契约）；PATCH 仅发 `display_name/status/password`；列表角色列改为读取 `grants` 或后端补齐字段。授权“静默成功”属安全隐患，修复前应禁用该按钮。

#### B-08 总览页依赖不存在的 `/overview` 聚合端点且无降级
- 位置：`src/api/modules/overview.ts:19`、`src/views/OverviewView.vue:19-21`
- 描述：`GET /overview` 既不在 `openapi.json` 也不在后端路由中（`overview.ts` 注释自称 [EXT]）。真实后端下页面直接进错误态，UI-02 全页不可用；且即便 Mock 也缺少“近 24h 延迟概览”必要元素（`OverviewData` 无 p95 字段）。
- 修复建议：用现有端点并发聚合（`/runtimes`、`/nodes`、`/operations`、`/runtimes/{id}/metrics`）在前端 `Promise.allSettled` 组合，单端点失败只降级对应卡片；或后端补聚合端点并写入契约。

#### B-09 Channel 列表无条件枚举查表 → 空指针白屏
- 位置：`src/views/ChannelView.vue:244-245`
- 描述：`CONNECTION_DISPLAY[(row as Channel).connection_status].tag`。后端 `ChannelOut` **无 `connection_status`**（`schemas.py:529-537`）→ 取到 `undefined` → 渲染时 `TypeError: Cannot read properties of undefined (reading 'tag')`，整页白屏。
- 修复建议：所有“枚举 → 展示”查表一律加兜底：`const d = CONNECTION_DISPLAY[status] ?? {label:'未知',tag:'info'}`；同时清理散落的 `row as X` 断言（改 `defineProps`/泛型表格行类型）。

#### B-10 测试中心发起测试缺 `Idempotency-Key` → 后端 400
- 位置：`src/views/TestCenterView.vue:98`、`src/api/modules/tests.ts:9`
- 描述：后端 `POST /runtimes/{id}/tests` 强制 `Idempotency-Key`（`routes/jobs.py:37-46`），前端本次调用未传 `opts`（`testsApi.create` 虽支持 `opts` 却未使用）→ 400 `IDEMPOTENCY_KEY_REQUIRED`，UI-14 发起测试不可用；另有 `tool_policy` 含后端不接受的 `deny_write`、`timeout_seconds` 上限 600 > 后端 300。
- 修复建议：调用处传 `{ idempotencyKey: newIdempotencyKey() }`（复用 `utils/format.newIdempotencyKey`）；工具策略枚举与超时上限按后端 `Literal`/`le=300` 收敛；`compare_native/mcp_server_id/tool_name` 等后端不支持的字段需契约确认。

### 🟠 CRITICAL（2）

#### C-01 Mock 层默认启用且随生产构建产物发布
- 位置：`src/main.ts:17-21`、`.env`（`VITE_USE_MOCK=true`）、构建产物 `dist/assets/browser-*.js`（343 KB）
- 描述：`useMock()` 在 `VITE_API_BASE_URL` 为空时**默认返回 true**；`main.ts` 只在运行时动态 import，未做 `import.meta.env.PROD` 门禁，导致 Mock（含演示账号、内存假数据、`document.cookie` 会话补写）会被打进 dist，任何未显式配置 env 的部署都会以“假数据 + 弱会话”运行。这违背“生产必须接真实后端”的基本安全假设，也让验收无法区分真假。
- 修复建议：`if (import.meta.env.DEV && useMock())` 才加载 MSW；生产构建若 `VITE_USE_MOCK==='true'` 直接 `throw`；把 mock 代码拆到独立 entry 并在 `vite.config` 用 `define` + `manualChunks` 剔除。

#### C-02 重启确认框“在途任务数”恒为 0，误导性高风险提示
- 位置：`src/components/OperationConfirmDialog.vue:27,98-101`（`props.runtime?.in_flight_tasks ?? 0`）
- 描述：后端 `RuntimeOut` 无 `in_flight_tasks`（`schemas.py:112-126`），真实环境永远落到 `?? 0` → 对话框显示绿色「0（无在途任务）」，而实际可能有在途会话。需求 §6.3 明确要求展示在途任务数用于决策，这是**会导致真实业务中断的安全信息错误**。
- 修复建议：字段缺失时展示「未知（后端未提供）」并置为 warning，不得显示为 0；契约侧补 `in_flight_tasks` 或改用 `/operations?runtime_id=&status=running` 计数。

### 🟡 MAJOR（15）

#### M-01 vue-tsc 降级 2.2.12 无事实依据，降低了类型检查强度
- 位置：`package.json:43`（`"vue-tsc": "^2.2.12"`）、提交 `defe054`
- 证据：见 §2.3 双版本对照（当前 HEAD 下 3.0.0 = 0 error；父提交下 3.0 多报的 2 条为真实错误，2.2.12 漏报）。
- 修复建议：恢复 `vue-tsc@^3`，`npm run typecheck` 纳入 CI；如确有 3.x 回归，需在报告中附最小复现与 issue 链接，而不是仅降级。

#### M-02 无 ESLint 配置，`lint` 门禁形同虚设
- 位置：`package.json:14`、仓库根（缺失 `eslint.config.js`）；实测 `npm run lint` 退出码 2
- 修复建议：补 `eslint.config.js`（`typescript-eslint` + `eslint-plugin-vue` flat config），先 `--max-warnings 0` 收敛现有告警。

#### M-03 `openapi.d.ts` 生成后零引用，契约漂移无护栏
- 位置：`src/api/generated/openapi.d.ts`（24 个 `/api/v1` path）、`src/api/types.ts:1-9`
- 描述：生成物未被任何模块 import；`types.ts` 手写基线 + Mock 按手写类型实现 → 契约错误（B-01/B-02/B-04…）在单测与冒烟中全部“自洽通过”。
- 修复建议：`api/modules` 的 URL 用 `keyof paths` 约束、请求/响应用 `components['schemas'][...]`；加一条 `tests/contract.test.ts`：遍历 `openapi.json` 的 path+method，断言前端 `modules` 声明的端点集合是其后端子集（多余端点必须显式列在 `EXT_ENDPOINTS` 白名单）。

#### M-04 Runtime/Node 输出字段缺失，UI-03/04/06 必要元素失真
- 位置：`src/api/types.ts:144-198`；后端 `schemas.py:93-126`
- 描述：`group_ids/tags/capabilities/components/effective_config_sha256/desired_version_no/applied_version_no` 与 `docker_version/containers/capacity/capabilities` 后端均未返回 → 标签筛选恒空、组件健康/能力标签空白、Node 的 Docker 版本/容器概览/容量列空白（`NodeListView.vue:148-155`）。
- 修复建议：推动后端补齐（属 UI-06 验收要点，不能靠前端隐藏）；前端在字段缺失时显示「未上报」而非空白。

#### M-05 配置草稿保存无后端支撑，`If-Match` 乐观锁空转
- 位置：`src/api/modules/config.ts:32-34`、`src/views/ConfigPublishView.vue:145-160`、`src/api/types.ts:565-583`
- 描述：后端无 `PATCH /config-versions/{id}`；`ConfigVersionOut` 也无 `etag` → `ifMatch: editVersion.value.etag` 永远 `undefined`，`ETAG_MISMATCH` 分支为死代码。UI-08「保存草稿」不可用，「未发布内容不影响线上」无法验证。
- 修复建议：后端补 PATCH + `etag`（或在契约中明确草稿仅由 POST 新建）；前端在无 `etag` 时不得声称有并发保护。

#### M-06 校验/发布响应形状不符，UI-13 关键信息显示 undefined
- 位置：`src/views/ConfigPublishView.vue:516-533`（`validateResult.ok/change_type/errors[].path`）、`:307-320`（`res.operation_id/target_count/change_type`）
- 描述：后端 `ValidationOut{valid, errors:string[]}`、`PublishOut{version, affected_runtime_ids}`。结果：校验弹窗永远判为失败并按对象取字段（表格空行）、变更类型标签渲染 `undefined`；发布成功提示「将影响 undefined 个 Runtime」、`publishJobId=undefined` → 无法跳转 Job 跟踪。
- 修复建议：按后端形状改写（`valid`/`errors: string[]`；发布后用 `affected_runtime_ids` 展示影响清单，Job 通过 `GET /operations?...` 或后端补充 `operation_id` 关联）。

#### M-07 指标/日志接口形状与能力缺失（UI-16）
- 位置：`src/views/MetricsLogsView.vue:32-45,139`、`src/api/modules/observability.ts:5-8`
- 描述：后端 metrics 为 `PageEnvelope[MetricOut]`（`items`），前端期望 `{samples, bucket_minutes, sampling_note}` → 图表/表格全空；`sampling_note`（统计口径，UI-16 验收要点）后端未提供；`/runtimes/{id}/logs` 端点不存在 → 日志区 404。另 UI-16 要求“导出”，前端未实现。
- 修复建议：metrics 改读 `items`；口径说明改由统一文案 + `sample_count` 呈现并推动后端补 `sampling_note`；日志端点需后端补或前端明确标注“暂不可用”；补导出（CSV 由前端基于当前页数据生成即可）。

#### M-08 测试中心端点/枚举/上限与后端不符（UI-14）
- 位置：`src/api/modules/tests.ts:7-12`、`src/views/TestCenterView.vue:31,47,123`
- 描述：`GET /tests`、`POST /tests/{id}:cancel` 不存在（后端为 `/runtimes/{id}/tests` 与 `/tests/{id}`，且无 cancel 路由）；`tool_policy` 含 `deny_write`（后端 Literal 仅两项）；`timeout_seconds` 上限 600（后端 `le=300`）；`compare_native` 后端无对应字段（L4 对照需求无实现）。
- 修复建议：按后端路由/枚举收敛；取消能力若后端未提供，前端应移除按钮而非留 404 入口；L4 对照需与后端共同定契约。

#### M-09 Runner Policy 三端点后端完全不存在（UI-12）
- 位置：`src/api/modules/config.ts:47-55`、`src/views/RunnerPolicyView.vue:45-132`
- 描述：`/runner-policy/global`、`/runtimes/{id}/runner-policy`（GET/PUT/DELETE）均不存在 → 页面打开即错误态，「不允许产生无预算循环」的核心配置不可用（前端校验 `validation.ts` 已实现 1~20、direct→0 等，属“校验有、落库无”）。
- 修复建议：后端补端点或前端改为随配置版本（`ConfigBody.runner`）编辑；在此之前页面应显示明确的“后端能力待接入”。

#### M-10 组件验证类端点缺失（UI-07/09/10 关键交互不可用）
- 位置：`providers.ts:23`（`:test-connection`）、`mcp.ts:20-22`（`:discover-tools`、工具测试）、`ChannelView.vue:122-135`（仅前端校验）
- 描述：Provider 连接测试、MCP 工具发现/只读工具测试、Channel 连接验证均无后端实现 → UI-07「连接测试」、UI-09「发现/测试（高风险阻断）」、UI-10「验证/监控」的实际能力缺失。前端对 MCP 高风险测试的二次确认（`McpView.vue:246-252`）做得好，但无接口支撑。
- 修复建议：补齐后端接口并写入契约；前端保留阻断逻辑，接口未就绪时不渲染按钮。

#### M-11 Artifact 无 `status`、发布端点缺失，UI-08「草稿不影响线上」无法成立
- 位置：`src/api/modules/profiles.ts:16-19`、`src/views/ProfileEditorView.vue:88,175-190`、`src/api/types.ts:312-324`
- 描述：后端 `ArtifactOut` 无 `status`（`schemas.py:442-451`），前端靠 `draft/published` 区分草稿与线上；`POST .../artifacts/{aid}:publish` 不存在。结果：所有 artifact 的 `status` 为 `undefined` → `publishedArtifact` 恒 null，发布按钮逻辑不可达。
- 修复建议：后端补 `status`/发布端点，或改为「版本号 + 当前生效版本指针」模型；前端同步。

#### M-12 备份恢复端点不存在（UI-18）
- 位置：`src/api/modules/audit.ts:10`、`src/views/AuditBackupView.vue:112`
- 描述：后端只有 `GET /backups/{id}/verify`，无恢复（演练）端点 → 恢复按钮 404；UI-18「恢复演练入口」不可用。同时审计事件缺 `before_sha256/after_sha256/detail` → 「变更对比」无数据。
- 修复建议：后端补恢复演练端点；审计对比改用 `GET /audit-events/export` 或后端补哈希字段。

#### M-13 审计导出能力缺失（UI-18 验收要点）
- 位置：`src/views/AuditBackupView.vue`（全文件无导出逻辑，`grep 导出` 无命中）；后端已提供 `GET /audit-events/export`
- 修复建议：补导出按钮，走 `GET /audit-events/export`（`responseType: 'blob'`），并显示脱敏提示。

#### M-14 缺少页面/组件级测试与契约测试，回归防线不足
- 位置：`tests/*.test.ts`（8 文件，纯函数）；`vite.config.ts:36-42`（`environment: 'node'`，组件测试无 jsdom 默认）
- 描述：18 个页面零测试；`apiClient.test.ts` 只断言 `{data}` 解包成功，**未覆盖平铺 `PageEnvelope`**；Mock 与前端同源导致冒烟无法发现契约错误（本轮 10 个 BLOCKER 全部逃逸）。
- 修复建议：为 B-01/B-02/C-02 等补回归测试；至少对每个页面做“渲染 + 关键交互”组件测试（`@vue/test-utils` + jsdom）；引入 §M-03 的契约测试。

#### M-15 状态安全与事件通道健壮性
- 位置：`src/utils/jobEvents.ts:44-47`（`onclose` 仅置空，无重连/心跳）、`src/composables/useJobWatch.ts:62-75`
- 描述：WS 断线后仅靠轮询（150×2s）兜底，无退避重连，页面长时间停留后事件通道永久失效；`ws` 为模块级单例，多页面共享时若被误 close 会影响其他订阅者（`jobEvents.ts:54-58` 在 listeners 归零时关闭）。
- 影响：Job 状态更新在长会话下退化为纯轮询（可接受但不理想），多标签页/多组件并发时事件丢失风险。
- 修复建议：增加指数退避重连与心跳；连接生命周期按“引用计数”管理；轮询到上限时明确提示并可续期。

### 🟢 MINOR（6）

1. `src/utils/permissions.ts:152-157` `filterMenuByPermissions` 读取 `meta.permissions`（复数），而 `RouteMeta` 声明的是 `permission`（单数，`router/index.ts:10-18`）——该函数当前未被使用，但语义不一致，易误用致菜单泄露；建议删除或改为 `meta.permission`。
2. `src/views/OverviewView.vue:85-98` 卡片用 `div role="button"` 实现下钻，缺少 `aria-label` 与键盘焦点样式（有 `tabindex`/`keyup.enter`，但可访问性不完整）；表格行内操作按钮亦缺 `aria-label`。
3. `src/composables/useAsyncData.ts:24-41` 无请求取消/去重（无 `AbortController`，`signal` 已在 `RequestOptions` 预留但从未使用），快速切换筛选时存在“旧响应覆盖新响应”风险（`stale response overwrite`）。
4. `src/views/LoginView.vue` 在 Mock 模式展示演示口令提示（`auth.demoPasswordHint`），建议仅在 `import.meta.env.DEV && useMock()` 下渲染，避免演示信息进入生产 UI。
5. `vite.config.ts:18` `chunkSizeWarningLimit: 1600` 掩盖了 `element-plus` 1.07 MB 的 chunk；建议按需引入 Element Plus 组件与图标（当前全量 `app.use(ElementPlus)` + 全量图标注册）。
6. 代码中 `row as X` 断言密集（如 `SecretsView.vue:174,177`、`ChannelView.vue:237`、`McpView.vue:304`），绕过 strict 检查；建议用 `el-table` 的泛型行类型或 `defineProps` 收敛。

---

## 6. 需求覆盖对照表（UI-01 ~ UI-18）

图例：✅ 覆盖（前端实现 + Mock 可演示）｜⚠️ 部分（元素/交互有缺口）｜❌ 缺口（无实现或接真实后端不可用）

| 页面 | 前端页面 | 必要元素/关键交互 | 覆盖 | 缺口说明 |
|---|---|---|---|---|
| UI-01 登录 | `LoginView.vue` | 用户名/密码/会话提示；登录/退出/密码更新；错误不泄漏账号存在性 | ⚠️ | 登录、退出、错误文案统一（Mock 返回同一 `INVALID_CREDENTIALS`）✅；`change-password` 后端无路由（B-01 表），密码更新 404；CSRF 刷新丢失（B-03） |
| UI-02 总览 | `OverviewView.vue` | Online/Degraded/Offline、节点数、失败任务、近 24h 延迟；指标下钻、按组过滤 | ❌ | 依赖不存在的 `/overview`（B-08）；无“近 24h 延迟概览”字段；按组过滤依赖 `group_ids`（后端缺，M-04） |
| UI-03 Runtime 列表 | `RuntimeListView.vue` | 表格/搜索/筛选/标签/版本/Last Seen/操作菜单；注册、筛选、批量；P0 排序分页 | ⚠️ | 排序/分页/搜索/批量重启 ✅（`:66-72,211-288`）；标签筛选依赖后端缺失的 `tags`（M-04）；列表信封崩溃（B-01） |
| UI-04 Runtime 详情 | `RuntimeDetailView.vue` | 状态/能力/版本/配置差异/模型/Channel/MCP；重启、测试、跳转配置；区分期望/实际 | ⚠️ | 期望/实际/Last Good + Diff + 三级来源 ✅；能力/组件健康/在途任务后端缺（M-04/C-02）；重启 422（B-04） |
| UI-05 注册向导 | `RuntimeRegisterView.vue` | Node/名称/分组/一次性 Token/部署命令；创建、复制令牌、检测上线；Token 仅一次且限时 | ✅ | 三步向导 + `TokenOnceDialog` + 2 分钟有界检测（40×3s）实现良好；仅 `EnrollmentOut.token_id` 未使用（无影响） |
| UI-06 Node 列表 | `NodeListView.vue` | Supervisor 心跳/Docker 版本/容器概览/容量；节点登记、受限操作；断开不可误操作 | ⚠️ | 列与“断开时禁用操作”✅；Docker/容器/容量/能力字段后端缺（M-04） |
| UI-07 Provider | `ProviderView.vue` | Endpoint/模型 ID/参数/密钥引用；新建/编辑/连接测试；字段与 Schema 对齐 | ⚠️ | 表单 + 校验（`validateBaseUrl` 禁 `file://`、公网强制 HTTPS）✅；连接测试 404（M-10）；`secret_name/health/etag` 后端缺 |
| UI-08 Profile/SOUL/Skill | `ProfileEditorView.vue` | Markdown 编辑、版本 Diff、预览、技能依赖；保存草稿、验证、发布 | ⚠️ | Markdown 编辑/预览（DOMPurify）/行级+JSON Diff ✅；草稿 `status` 与发布端点缺失（M-11）；“技能依赖”未实现 |
| UI-09 MCP 管理 | `McpView.vue` | 连接信息/Tool 清单/风险级别/授权列表；发现、连接测试、只读工具测试；高风险阻断 | ⚠️ | 列表/风险标签/白名单/高风险二次确认 ✅；发现与工具测试端点路径错或不存在（B-05/M-10） |
| UI-10 企微 Channel | `ChannelView.vue` | 机器人身份/凭证引用/消息策略/连接状态；验证、发布、监控；不展示明文 | ⚠️ | 白名单禁通配符校验 ✅、`SecretValueInput` 只写不读 ✅；`connection_status` 缺失致白屏（B-09）；验证仅前端、无发布/监控 |
| UI-11 Memory/Session | `MemorySessionView.vue` | 历史上限/压缩策略/共享记忆；保存/验证/发布；16K/32K 预算提示 | ✅ | 预算预置与提示、草稿版本化提交均实现（`:89-110,275-290`），保存走 config-versions（受 M-05 影响的是 PATCH 路径） |
| UI-12 Runner 策略 | `RunnerPolicyView.vue` | 模式/模型调用预算/工具批次/Thinking/超时；选择策略、测试、发布；不允许无预算循环 | ⚠️ | 前端校验完备（`max_model_calls 1~20`、`direct→max_tool_rounds=0`、`fast_tool≤1`）✅；但三个端点后端不存在（M-09），“测试/发布”无实现 |
| UI-13 配置发布中心 | `ConfigPublishView.vue` | 版本列表/差异/依赖检查/发布进度/灰度状态；发布/暂停/回滚；失败原因到具体 Runtime | ❌ | 列表、Compare、预览（差异+影响+变更类型）、容器重建二次确认、回滚 ✅；但 `:validate/:publish/:preview` 路径错（B-05）+ 响应形状不符（M-06）+ 依赖检查/灰度状态监控/暂停均缺失；“失败原因到具体 Runtime”无 `per_runtime` 数据 |
| UI-14 Agent 测试中心 | `TestCenterView.vue` | Runtime/模式/Prompt/工具 Mock/实时 Trace/结果；执行/中止/对照；严格隔离 Session | ⚠️ | TTFT/TTFV 分列 ✅、隔离提示 ✅、Trace 时间线 ✅；发起缺 Idempotency-Key（B-10）、取消/列表端点不存在（M-08）、L4 对照后端无字段 |
| UI-15 运维操作中心 | `OperationsView.vue` | Jobs/状态/阶段日志/发起人；重启/重建/升级/回滚；动作显示不可逆风险 | ⚠️ | Job 面板（阶段/耗时/逐 Runtime/健康结论）+ 有界轮询 ✅、高危不可逆提示 ✅；`GET /operations` 不存在（列表 404）、操作创建 422（B-04）、`requested_by_name/runtime_name` 后端缺 |
| UI-16 指标与日志 | `MetricsLogsView.vue` | TTFT/TTFV、模型/工具耗时、Token、错误率；过滤、导出、关联 trace；注明采样与口径 | ❌ | TTFT/TTFV P95 分列图表 ✅；metrics 形状不符致空表（M-07）、日志端点不存在、无导出、无 `sampling_note` |
| UI-17 用户/角色 | `UsersView.vue` | 用户/角色/资源组权限；添加/停用/重置；服务端二次授权校验 | ❌ | 列表/筛选/角色绑定 UI ✅；创建 422、编辑角色静默失效、`UserOut` 无角色字段（B-07）；“重置密码”字段名错误 |
| UI-18 审计与备份 | `AuditBackupView.vue` | 操作日志/变更对比/备份状态；查询/导出/恢复演练；普通角色不可删审计 | ⚠️ | 只读审计 + 无删除入口 ✅（符合 SEC-005）、备份创建/列表 ✅；导出缺失（M-13）、恢复 404（M-12）、变更对比字段缺失 |

**汇总**：✅ 2 页（UI-05、UI-11）｜⚠️ 11 页｜❌ 5 页（UI-02、UI-13、UI-16、UI-17 + B-01 导致的全站列表类页面实际不可用）。

### 6.1 §6.3 关键交互核查

| 要求 | 结论 |
|---|---|
| 全站三层状态（加载/空/错误）+ 操作五态 | ✅ `PageState` + `useAsyncData` 覆盖 18 个业务页中的 15 个（登录/注册向导/403/404 无需） |
| 发布差异 + 受影响 Runtime 数 + 变更类型 + 预计影响，不自动发布草稿 | ⚠️ 前端已实现“必须预览后才能发布”+ 变更类型分级 + 容器重建二次确认；但依赖 `:preview`（404）与响应形状不符（M-06），真实环境不可用 |
| 重启确认框（Runtime/Node/在途任务数/影响）+ 跳转 Job + 健康检查通过才算成功 | ⚠️ 确认框字段齐全、跳转 `/operations?job=` 正确；在途数恒 0（C-02）、操作创建 422（B-04） |
| TTFT 与 TTFV 分列 | ✅ `TestCenterView.vue:203-207,318-319`、`MetricsLogsView.vue:147-163` |
| Secret 默认掩码、只换不读回；Token 仅首次展示 | ✅ 前端实现严格（`SecretValueInput` 不接收明文、`SecretsView` 仅展示掩码、`TokenOnceDialog` 一次性）；但后端字段名不一致致创建/轮换失败（B-06），`SecretOut` 无 `masked_value`（掩码列空白） |
| config source 三级继承展示 | ✅ `RuntimeDetailView.vue:68-76,215-225`（公司默认/组模板/Runtime 覆盖 + 来源名称/版本） |
| 版本 Diff：Markdown 文本 + 结构化 JSON，支持分页与搜索 | ✅ `utils/diff.ts`（LCS + 大文本退化）、`DiffViewer.vue:45-69`（搜索/分页/仅看变更） |

### 6.2 §6.4 表单校验核查

| 字段 | 要求 | 结论 |
|---|---|---|
| Runtime `name` | 1~100，组内不重复 | ✅ `validation.ts:57-68` |
| Provider `base_url` | 合法 HTTPS/受控内网 HTTP，禁 `file://` | ✅ `:85-99`（含私网判定） |
| Provider `model_id` | 1~200 | ✅ |
| `context_window_tokens` | 2048~262144 | ✅ `:117-122` |
| Runner `mode` | direct/fast_tool/complex | ✅ 类型 + 下拉 |
| `max_model_calls` | 1~20，且 ≤ 组织上限 | ✅ `:169-175` |
| `max_tool_rounds` | 0~10；direct=0 | ✅ `:178-185`（另加 fast_tool≤1，符合 FR-003） |
| `max_visible_tools` | 0~50 | ✅ |
| Channel `allow_from` | 身份格式校验，禁默认任意用户 | ✅ `:282-293`（空列表 + 通配符阻断） |
| Secret `secret_value` | 单向提交，不回显 | ✅ 前端；❌ 提交字段名与后端不符（B-06） |
| MCP `transport/risk_level` | 枚举 | ✅，SSE 兼容提示 ✅ |

---

## 7. 安全审查

| 项 | 结论 |
|---|---|
| XSS | ✅ 全仓仅 1 处 `v-html`（`MarkdownView.vue:11-12`），输入必经 `renderMarkdown()`（marked + DOMPurify，禁 `script/iframe/object/embed/form/style/link/meta/base` 与内联事件）；日志按纯文本插值渲染（`MetricsLogsView.vue:204`），未用 HTML |
| 硬编码密钥 | ✅ 无；`.env` 未入库，`.env.example` 为占位；`.gitignore` 覆盖 `.env*` |
| CSRF | ❌ 刷新后 token 丢失（B-03）；请求拦截器对非 GET 自动加头 ✅、`withCredentials` ✅ |
| 认证/授权展示层 | ⚠️ 路由守卫（`router/index.ts:167-178`）+ 菜单过滤（`ConsoleLayout.vue:73-77`）权限码一致 ✅，viewer 无管理页入口 ✅；但 UI-17 角色编辑静默失效（B-07）会让管理员误以为已授予/已收回权限 |
| Secret 不回显 | ✅ 前端零回显路径；⚠️ 后端 `SecretOut` 含可选 `value` 字段（后端风险，建议评审时移除） |
| Token 一次性 | ✅ `TokenOnceDialog` + “关闭即不可再查”文案；Mock 亦不再回显 |
| 错误信息泄露 | ✅ 统一 `ApiError.userMessage`（含 `request_id`，不含堆栈）；登录失败统一文案，不区分账号存在性 |
| 依赖风险 | ⚠️ Mock 默认启用（C-01）；生产包含 MSW |

---

## 8. 亮点

1. **交互与需求贴合度高**：三层状态、发布前强制预览、容器重建二次确认、高风险操作原因必填、Job 阶段时间线、Token 一次性、Secret 只写不读，均按 §6.3/§6.4 逐条落地。
2. **纯逻辑抽离与单测**：`validation/diff/stateMachine/permissions/jobWatch` 均为无副作用纯函数，159 个用例覆盖边界（direct→0、context_window 上下限、LCS 大文本退化等），可读性与可测性好。
3. **Diff 能力**：文本 LCS + 超大输入退化 + JSON 结构化差异 + 搜索/分页，超出多数同类实现。
4. **有界轮询兜底**：`useJobWatch` 2s×150 次上限 + 终态即停 + 上限提示，避免无限轮询。
5. **安全默认**：`SecretValueInput` 组件层面拒绝接收明文；`TokenOnceDialog` 不留历史；日志纯文本渲染。

---

## 9. 修复优先级建议

1. **P0（必须先修，否则无法联调）**：B-01 列表信封 → B-02 会话形状 → B-03 CSRF → B-04 操作体 → B-05 路径 → B-06/B-07 写请求体 → B-08 总览 → B-09 白屏 → B-10 Idempotency-Key。
2. **P0 契约补全（后端/契约组）**：M-04/05/06/07/08/09/10/11/12 涉及的端点与字段（overview、runner-policy、logs、tests、secrets 字段、config PATCH/etag、artifact status/publish、backup restore、audit 导出）。
3. **P1（质量门禁）**：M-01 恢复 vue-tsc 3.x、M-02 ESLint 配置、M-03 契约测试 + 生成类型真正接入。
4. **P1 安全**：C-01 Mock 生产门禁、C-02 在途任务数误导。
5. **P2**：M-13/M-14/M-15 与全部 MINOR。

> 建议第 2 轮复审时，至少提供：① `npm run build` / `npx vitest run` / `npm run lint` 三份真实输出；② 一条“前端 → 真实后端”的端到端冒烟记录（登录 → 列表 → 重启 → Job 跟踪）；③ 契约测试文件与 `openapi.d.ts` 的引用位置。

---

*审查人：frontend_reviewer（前端代码审查工程师）· 本报告仅审查，未修改任何业务代码；未执行 push。*
