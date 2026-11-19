# FlashAgent Console Web 前端代码审查报告（第 2 轮 · 修复复审）

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 项目 | FlashAgent Console Web（Vue 3.5 + TS strict + Vite 7 + Pinia + Vue Router + Element Plus + MSW + vitest 4） |
| 仓库 / 分支 | `/opt/data/projects/flash-agent/frontend/flash-agent-frontend`（main，本地，未 push） |
| 复审基线 | 第 1 轮不通过于 `9b387c1`；开发方修复链 `e8b4e58 → bda27bf`（26 个 commit）；本轮验证 HEAD = **`bda27bf77278204ae8f7a90c368ecc11be4e1d13`**，工作树仅 `?? scratch/`（未跟踪取证目录） |
| 权威契约 | `docs/contracts/openapi.json`（**73 paths / 95 method 端点**，实测解析确认）+ 后端实现 `backend/flash-agent-backend/console/api/**` |
| 审查方式 | ① 只读代码审查（api 层 15 个模块、22 个视图、6 个 MSW handler、8 个测试文件、构建配置、dist 产物）；② **独立复跑三门禁**；③ **实机契约探针**（本地临时库启动真实后端，逐端点取证）；④ 第 1 轮 33 项逐条复验；⑤ vue-tsc 幻影错误的最小复现实验 |
| 审查日期 | 2026-11-19 |
| 审查结论 | ❌ **不通过（approved = false）** |

> 本轮性质为**修复复审**：第 1 轮 33 项中 **26 项完全闭环、6 项部分闭环、1 项留档接受**，但新发现 **2 个 BLOCKER、3 个 MAJOR**（其中 2 个 BLOCKER 均在真实后端上 **实机复现 400/405**，且在 Mock 模式下被 Mock 自身的能力上限掩盖——正是第 1 轮的核心教训）。因此仍不能放行。

---

## 2. 独立复跑（本轮亲自执行，原文摘录）

证据落盘：`docs/evidence/frontend_r2_gates/`（build.txt / vitest.txt / lint.txt / tcprobe*.txt / mock_vs_contract2.txt / front_vs_contract.txt / page_size_gt100_sites.txt）。

### 2.1 `npm run build`（vue-tsc --noEmit && vite build）

```
vite v7.3.8 building client environment for production...
✓ 1796 modules transformed.
dist/assets/element-plus-BkT02ruZ.js   1,074.24 kB │ gzip: 338.64 kB
dist/assets/vendor-BD7WPW2A.js           173.74 kB │ gzip:  66.24 kB
dist/assets/ProfileEditorView-G_KCPsLq.js 80.94 kB │ gzip:  27.82 kB
(!) Some chunks are larger than 500 kB after minification. ...
✓ built in 11.47s
BUILD_EXIT=0
```

✅ 通过。补充观察：
- `chunkSizeWarningLimit` 已恢复 500（MINOR-5 部分闭环），告警不再被掩盖；
- 构建另有 2 条 **rollup 循环动态导入告警**：`stores/auth.ts` 被 `api/client.ts` 动态导入但同时被 19 处静态导入；`router/index.ts` 被 `stores/auth.ts` 动态导入但被 `main.ts` 静态导入 → 动态 import 无法拆包（不阻塞，见 N-m5）。

### 2.2 `npx vitest run`

```
 RUN  v4.1.12 /opt/data/projects/flash-agent/frontend/flash-agent-frontend
 Test Files  8 passed (8)
      Tests  166 passed (166)
   Duration  4.73s (transform 2.63s, setup 0ms, import 3.15s, tests 3.61s, environment 2.93s)
TEST_EXIT=0
```

✅ 通过，与开发方声明 166/166 一致。用例有实质内容（平铺信封解包、幂等键自动生成、契约护栏拒绝臆造端点、CSRF 头规则、MeOut 扁平会话恢复、权限矩阵、Job 有界轮询等），不再是纯函数自证。

### 2.3 `npm run lint`

```
$ eslint .
LINT_EXIT=0
```

✅ 通过，**零 error / 零 warning（无任何输出）**。`eslint.config.js` 为 ESLint 9 flat config（typescript-eslint + eslint-plugin-vue + browser globals，排除 `scratch/`、`dist/`、`src/api/generated/**`）。

### 2.4 工具链版本核对

```
node_modules/vue-tsc/package.json      -> "version": "3.3.14"
node_modules/typescript/package.json   -> "version": "5.9.3"
```

✅ **未降级**：`package.json` 为 `vue-tsc: ^3.0.0`，实际解析 3.3.14（第 1 轮 M-01 已闭环）。

### 2.5 生产产物 MSW 核查

```
$ ls dist
assets  index.html  mockServiceWorker.js
$ grep -ril -e mockServiceWorker -e setupWorker -e msw dist/assets | wc -l
0
```

⚠️ **MSW 运行时代码未进 dist**（`browser-*.js` 已消失，`useMock()` 在 `import.meta.env.PROD` 下硬返回 false，`src/api/client.ts:22-28`），C-01 主体闭环；但 `public/mockServiceWorker.js`（9,666 B，`git ls-files` 确认入库）随 `vite build` **原样复制进 `dist/` 根目录**，"生产包无 MSW" 的表述不严谨（见 N-m1，无实际攻击面：未被任何生产代码 `register()`）。

---

## 3. 实机契约探针（本轮新增的验证手段）

第 1 轮的教训是"Mock 按前端期望实现 → 自证闭环"。本轮除静态比对外，额外做了**真实后端联调探针**：

- 环境：`backend/flash-agent-backend` venv + `migrate_and_bootstrap.py` 建**临时库** `scratch/r2/probe.db`，`uvicorn 127.0.0.1:8123` 启动，admin 会话登录；
- 方式：`curl` 逐端点发送**前端代码实际会发出的** method/path/query/body/头；
- 取证：原始响应体全部落盘 `docs/evidence/frontend_r2_live_probe/`（含 README 索引）；
- 收尾：探针进程已停止，未触碰项目正式库、未修改任何仓库代码。

### 3.1 正向验证（第 1 轮修复点确实生效）

| 探针 | 结果 | 说明 |
|---|---|---|
| `POST /auth/login` | **200** | `{data:{user:MeOut(roles[],grants[],permissions[]),csrf_token,expires_at}}`，`fa_csrf` Cookie 为非 HttpOnly → B-02/B-03 前提成立 |
| `GET /runtimes?page_size=100` | **200** | `{items,total,page,page_size,request_id}` 平铺信封 → B-01 成立 |
| `GET /operations?page_size=10&status=running` | **200** | 过滤参数与契约一致 |
| `POST /secrets {name,value}` | **201** | 返回 `configured/fingerprint/algorithm/key_version`，`value:null` → B-06 成立 |
| `POST /secrets {name,secret_value}`（旧字段） | **400** | `body.value Field required` → 证明旧实现必挂、新实现已对 |
| `POST /users {roles:[],scope_type,scope_id}` | **201** | `UserOut` 无 roles/grants（UI-17 无法展示角色，与前端"未上报"处理一致） → B-07 成立 |
| `POST /runtimes/{id}/operations {operation_type,params}` | **201** | `status:queued` → B-04 成立 |
| 写操作缺 `X-CSRF-Token` | **403** `CSRF_INVALID` | B-03 的重要性实证（前端从 `fa_csrf` Cookie 读 token 是必需项） |
| 发起测试缺 `Idempotency-Key` | **400** `IDEMPOTENCY_KEY_REQUIRED` | B-10 的前提成立，前端 client 已自动补头 |
| `POST /config-versions/{id}/validate` | **404** `VERSION_NOT_FOUND` | 路由存在（非 405），B-05 的斜杠风格成立 |

### 3.2 反向验证（本轮新发现的两个 BLOCKER，实机复现）

| 探针（= 前端实际请求） | 结果 | 证据文件 |
|---|---|---|
| `GET /runtimes?page_size=200` | **400** `VALIDATION_ERROR`：`Input should be less than or equal to 100` | `resp_runtimes_page_size_200.json` |
| `GET /nodes?page_size=200` | **400** 同上 | `resp_nodes_page_size_200.json` |
| `GET /operations?page_size=200` | **400** 同上 | `resp_operations_page_size_200.json` |
| `GET /config-versions?page_size=200` | **400** 同上 | `resp_config-versions_page_size_200.json` |
| `GET /secrets?page_size=200` | **400** 同上 | `resp_secrets_page_size_200.json` |
| `GET /secret-bindings?page_size=200` | **400** 同上 | `resp_secret-bindings_page_size_200.json` |
| `GET /profiles/{id}/artifacts?page_size=200` | **400** 同上（page_size=100 时才是 404 PROFILE_NOT_FOUND） | `pa200.json` / `pa100.json` |
| `POST /profile-artifacts/{id}:publish`（前端当前路径） | **405 Method Not Allowed** | `pubwrong.json` |
| `POST /profiles/{pid}/artifacts/{aid}:publish`（契约路径） | **404 ARTIFACT_NOT_FOUND**（路由存在） | `pubright.json` |
| `PATCH /profile-artifacts/{id}`（前端留有但未使用） | **405** | `patchwrong.json` |
| `POST /runtimes/{id}/tests {timeout_seconds:301/400}` | **400** `Input should be less than or equal to 300` | `t301.json` / `t400.json` |
| `POST /runtime-groups/{id}/members`（Mock 缺此 handler） | **404 GROUP_NOT_FOUND**（路由存在） | `gm.json` |

---

## 4. 第 1 轮问题逐项核销表（33 项）

### 4.1 🔴 BLOCKER（10）

| # | 问题 | 结论 | 独立复验证据 |
|---|---|---|---|
| B-01 | 列表信封解包 | ✅ **闭环** | `client.apiList` 直接读平铺 `items/total/page/page_size`（`src/api/client.ts:199-209`）；实机 `GET /runtimes` 返回平铺信封并与代码一致；`tests/apiClient.test.ts` 有"平铺信封归一化"与"items 缺失防御"用例 |
| B-02 | 登录/me 用户与权限形状 | ✅ **闭环** | `authApi.login→LoginResult`，store 取 `res.user` + `res.user.permissions`（`stores/auth.ts:49-56`）；`MeOut` 实机返回扁平 `roles:string[]`/`grants[]`/`permissions[]`，与 `types.ts`（由 generated schema 派生）一致 |
| B-03 | CSRF 刷新丢失 | ✅ **闭环** | `getCsrfToken()` 优先读 `fa_csrf` Cookie（非 HttpOnly，实机登录确认下发），回退 sessionStorage/内存（`client.ts:86-99`）；缺头时后端 403 实证 |
| B-04 | 运维操作请求体 | ✅ **闭环** | `OperationCreate{operation_type,params}`（`RuntimeDetailView.vue:128-131`、`RuntimeListView.vue:130-136`）；实机 `POST …/operations` **201** |
| B-05 | 冒号/斜杠路径 | ⚠️ **基本闭环，残留 2 处** | 85 个 API 调用点逐一比对，仅 2 处不匹配且都在 `profiles.ts`（见 **B-11**）；validate/publish/rotate/discover/enrollment 等实机/契约均正确 |
| B-06 | Secret 请求体字段 | ✅ **闭环** | `secretsApi.create({name,value})`、`rotate(…,{value})`；实机 201 / 旧字段 400 |
| B-07 | 用户创建/角色负载 | ✅ **闭环** | `UserCreate` 用 `roles:string[]` + `scope_type:'global'`/`scope_id:''`，PATCH 仅 `display_name/password/status`；角色编辑改为明示"后端能力未就绪"（`UsersView.vue:171,252`）；实机创建 201 |
| B-08 | 总览依赖 `/overview` | ⚠️ **实现闭环但被新 BLOCKER 击穿** | `OverviewView` 改 `Promise.allSettled` 聚合 5 个真实端点并单卡片降级（`OverviewView.vue:37-62`），`overviewApi.get()` 显式抛 `CapabilityUnavailableError`；**但 5 个请求里 4 个带 `page_size=200` → 实机 400**，总览卡片实际全空（见 **B-12**） |
| B-09 | Channel 空指针白屏 | ✅ **闭环** | `connectionOf()` 由 `secret_configured` 推导，枚举固定取值，查表不可能命中 undefined（`ChannelView.vue:33-51,260`）；`apiList` 对非数组 items 兜底空列表 |
| B-10 | 测试发起缺 Idempotency-Key | ✅ **闭环** | 写操作拦截器自动补 UUID 幂等键（`client.ts:129-136`），并有单测；实机缺头 400 证明必要性 |

### 4.2 🟠 CRITICAL（2）

| # | 问题 | 结论 | 证据 |
|---|---|---|---|
| C-01 | MSW 随生产构建发布 | ✅ **闭环（附小残留）** | `main.ts:20` `import.meta.env.DEV && useMock()`；`useMock()` 在 PROD 硬 false；dist/assets 无 MSW 代码（grep 0 命中）。残留：`dist/mockServiceWorker.js` 由 `public/` 原样拷贝（见 N-m1） |
| C-02 | 重启确认框在途任务数恒 0 | ✅ **闭环** | `RuntimeOut.in_flight_tasks` 已在契约中（实机返回 `"in_flight_tasks":0`）；`OperationConfirmDialog.vue:28-32,104-106` 当值非 number 时展示「未知（后端未上报，请谨慎评估影响）」warning 态，不再恒 0 |

### 4.3 🟡 MAJOR（15）

| # | 问题 | 结论 | 证据 |
|---|---|---|---|
| M-01 | vue-tsc 降级无依据 | ✅ **闭环（并在本轮被独立复现证实）** | vue-tsc 3.3.14 未降级；`#6322` 幻影错误本轮**最小复现成功**（§8） |
| M-02 | 无 ESLint 配置 | ✅ **闭环** | `eslint.config.js` 存在，`npm run lint` EXIT=0 零告警 |
| M-03 | openapi.d.ts 零引用 / 无漂移护栏 | ⚠️ **主体闭环，护栏覆盖不足** | wire 实体改为 `S[...]` 派生（59 处），仅剩信封/查询参数/FE 扩展 28 个手写类型（其中 `ConfigBody/McpTool/TestMetrics/TestResult` 对应后端 `object` 自由结构，契约本身不约束，属可接受残留）；`contract.ts` 做编译期路径集合断言 + 运行期 method+path 校验；**但**：① 修复报告称的 `tests/contract.test.ts` **不存在**；② 护栏只校验 method+path，**不校验 query 参数取值范围与 body 枚举**，因此没拦住 B-12（page_size=200）与 N-M1（timeout=600） |
| M-04 | Runtime/Node 输出字段缺失 | ✅ **闭环（显式"未上报"）** | `RuntimeDetailView.vue:216,229-231`、`NodeListView.vue:216-221`、`UsersView.vue:171` 均改为明示未上报；契约仍无 docker_version/containers/capacity（属后端缺口，已登记） |
| M-05 | 配置草稿 PATCH / If-Match 空转 | ✅ **闭环** | 契约含 `PATCH /config-versions/{id}`；后端 `version_payload()` 令 `etag == body_sha256`（`services/config_service.py:337-338`），前端 `configApi.versions.update(…, etag)` 用真实 etag；缺失 428 / 不匹配 409 已接线 |
| M-06 | 校验/发布响应形状 | ✅ **闭环** | `ValidationOut{valid,errors:string[]}`、`PublishOut{version,affected_runtime_ids}`、回滚 `ConfigRollbackOut.operation_id`（`ConfigPublishView.vue:218,333-334,440`） |
| M-07 | 指标/日志形状与导出 | ✅ **闭环** | metrics 走 `apiList` 读 `items`（MetricOut）；`/runtimes/{id}/logs` 已进契约并接线（LogQuery limit/before/level，实机 le=200 与前端 200 一致）；CSV 导出前端生成 8 列；`sampling_note` 以静态口径文案替代（明示） |
| M-08 | 测试中心端点/枚举/上限 | ⚠️ **端点/枚举闭环，超时上限未闭环** | per-runtime 列表 ✓、`tool_policy` 仅 `read_only|mock_write_tools` ✓、取消按钮禁用+提示 ✓；**但表单 `:max="600"` 与契约 `le=300` 冲突**（见 N-M1） |
| M-09 | Runner Policy 三端点不存在 | ✅ **闭环（显式降级）** | `config.ts:73-90` 全族抛 `CapabilityUnavailableError`；`RunnerPolicyView` 表单一律 `disabled` + 「后端能力未就绪」横幅 |
| M-10 | 组件验证类端点缺失 | ✅ **闭环（显式降级）** | provider `:test-connection` 按钮 disabled + tooltip；MCP 工具级测试降级、`/discover` 已接线；Channel 仅前端校验并标注 |
| M-11 | Artifact status/发布缺失 | ⚠️ **状态闭环，发布路径错误** | 契约 `ArtifactOut.status: draft|published` 已存在（修复报告"无 status"表述有误），`ProfileEditorView` 按 status 渲染/按钮/只读 ✓；**但发布请求打到不存在的 `/profile-artifacts/{id}:publish`（实机 405）** |
| M-12 | 备份恢复端点不存在 | ✅ **闭环（显式降级）** | 恢复演练按钮 disabled + tooltip（`AuditBackupView.vue:299-300`）；审计 `detail/before_sha256/after_sha256` 缺失时明示"无变更详情" |
| M-13 | 审计导出缺失 | ✅ **闭环** | `auditApi.export` 走 `GET /audit-events/export`（json 信封 `{items,count,masked,chain_version}`），前端生成 12 列 CSV；`limit=5000` 在契约 `le=20000` 内（已核对） |
| M-14 | 缺页面/契约测试 | ✅ **闭环（有改进空间）** | 8 文件 166 用例，覆盖信封/幂等/CSRF/权限/守卫/Job 轮询/契约护栏；仍无视图级组件测试、无"模块端点集合 ⊆ 契约 + 参数范围"的静态测试（建议项） |
| M-15 | 状态安全与事件通道健壮性 | ✅ **闭环（显式降级）** | 后端无浏览器 `/ws/events` → 仅 `VITE_WS_URL` 显式配置启用；启用时指数退避 1s→30s、5 次后停、30s 心跳、listener 引用计数；轮询第 150 次可"续期" |

### 4.4 🟢 MINOR（6）

| # | 结论 | 证据 |
|---|---|---|
| MINOR-1 | ✅ 修复 | `permissions.ts:170` 改 `meta.permission`（单数），测试 fixture 同步 |
| MINOR-2 | ✅ 修复 | 概览卡片 `aria-label` + `keyup.space.prevent`、Runtime 名称按钮 `aria-label`（`OverviewView.vue:145,174`） |
| MINOR-3 | ✅ 修复 | `useAsyncData` 序号 + AbortController 双保险，signal 透传（`useAsyncData.ts:27-59`） |
| MINOR-4 | ✅ 修复 | `isDevMock = import.meta.env.DEV && useMock()` 门控演示口令提示（`LoginView.vue:17,69`） |
| MINOR-5 | ⚠️ 部分修复 | `chunkSizeWarningLimit: 500` 已恢复（告警真实可见）；按需引入 Element Plus 未做（element-plus chunk 仍 1,074 kB / gzip 338 kB）——与开发方自述一致 |
| MINOR-6 | 📝 保留并留档 | 全仓仍有 **62 处** `row as X`（非"26 处"，26 是尝试类型化的插槽数）；`scratch/minor6_evidence.txt` 记录 el-table `DefaultRow` 与窄化行类型 `TS2345` 冲突，理由成立，属可接受的存量债务 |

**核销汇总（33 项）**：**完全闭环 26 项**（BLOCKER 8 + CRITICAL 2 + MAJOR 12 + MINOR 4，含显式降级）；**部分闭环 6 项**（B-05、B-08、M-03、M-08、M-11、MINOR-5，各有明确残留）；**留档接受 1 项**（MINOR-6，理由成立）。整体修复质量与第 1 轮相比是**实质性重构级修复**，契约漂移面从"系统性"收敛到"个别点"，但未清零。

---

## 5. 新发现问题（本轮新增，按严重度）

### 🔴 BLOCKER（2）

#### B-11 【B-05 同类残留】Artifact 发布请求打到不存在的路径 → 405，UI-08「发布」100% 失败

- 位置：`src/api/modules/profiles.ts:26-28`
  ```ts
  publishArtifact: (_profileId: string, artifactId: string, opts?) =>
    apiPost<ProfileArtifact>(`/profile-artifacts/${artifactId}:publish`, undefined, opts),
  ```
- 契约与后端：`POST /api/v1/profiles/{profile_id}/artifacts/{artifact_id}:publish`（`openapi.json`；后端 `console/api/routes/resources.py:180`）。`/profile-artifacts/{artifact_id}` **只有 GET**（`resources.py:210`）。
- 实机复现：`POST /api/v1/profile-artifacts/x:publish` → **405 Method Not Allowed**；`POST /api/v1/profiles/p/artifacts/x:publish` → 404 `ARTIFACT_NOT_FOUND`（路由存在）。
- 影响：`ProfileEditorView.vue:188` 的「发布」按钮（UI-08 需求必备交互"保存草稿、验证、发布"）接真实后端**必失败**；Mock 侧注册的是契约路径（`mocks/handlers/resources.ts:484`），因此 Mock 演示下同样失败（只给一条通用错误提示）。
- 成因：`_profileId` 参数被弃用（下划线前缀），说明改造时只核了"端点是否在契约里"，没核"URL 是否拼对"。
- 修复建议：`apiPost(\`/profiles/${profileId}/artifacts/${artifactId}:publish\`)`，参数改回 `profileId`；补一条契约测试断言该 URL 命中 `paths`。

#### B-12 【系统性】`page_size=200` 超出契约上限 100 → 实机 400，8+ 页面主流程/下拉不可用

- 位置（共 **16 处调用点 / 13 个文件**，完整清单见 `docs/evidence/frontend_r2_gates/page_size_gt100_sites.txt`）：
  - `src/api/modules/profiles.ts:22`（artifacts 硬编码 `page_size: 200`）
  - `src/views/OverviewView.vue:41-44`（`SAMPLE_LIMIT = 200`，runtimes/nodes/operations/config-versions 四连）
  - `src/views/RuntimeRegisterView.vue:46`、`RuntimeGroupsView.vue:22`、`RunnerPolicyView.vue:64`、`ConfigPublishView.vue:86`、`TestCenterView.vue:145`、`OperationsView.vue:83`、`MetricsLogsView.vue:154`（`GET /runtimes?page_size=200`）
  - `src/views/ProviderView.vue:51`、`ChannelView.vue:64`、`McpView.vue:59`（`GET /secrets?page_size=200`）
  - `src/views/SecretsView.vue:61`（`GET /secret-bindings?page_size=200`）
- 契约/后端：所有列表端点 `page_size: int = Query(20, ge=1, le=100)`（`fleet.py:192,250`、`ops.py:80`、`configs.py:74,132`、`secrets.py:49,121`、`resources.py:147` …），`openapi.json` 中每个 `page_size` 均 `maximum: 100`。
- 实机复现（§3.2）：上述 7 类端点 `page_size=200` 全部返回 **400 `VALIDATION_ERROR`：`Input should be less than or equal to 100`**；同端点改 100 即 200。
- 影响（接真实后端）：
  - `ProfileEditorView` 的文档列表 → 400 → **UI-08 无法打开/编辑/发布任何 SOUL/AGENTS/SKILL**；
  - 7 个页面的 **Runtime 下拉为空**（Operations/TestCenter/MetricsLogs/RunnerPolicy/RuntimeGroups/RuntimeRegister/ConfigPublish）；
  - `SecretsView` 绑定列为空；Provider/Channel/MCP 的 **Secret 选择器为空**（无法引用密钥）；
  - `OverviewView` 5 个聚合请求中 4 个 400 → 总览卡片全空（B-08 的修复被此缺陷抵消）。
- 为何逃逸：`src/mocks/helpers.ts:99` 的 mock 分页上限写的是 `Math.min(200, …)`——**Mock 的能力上限比真后端宽 2 倍**，这是"Mock 镜像不真实"的典型表现（§6）。
- 修复建议：全局把分页上限收到 ≤100（建议在 `apiList` 里对 `page_size` 做 `Math.min(100, …)` 兜底并 `console.warn`），`SAMPLE_LIMIT` 改 100；补一条参数范围契约测试（见 M-03 加固建议）。

### 🟡 MAJOR（3）

#### N-M1 测试发起超时上限仍为 600（契约 le=300）→ 301~600 秒输入必 400

- 位置：`src/views/TestCenterView.vue:277` `<el-input-number v-model="form.timeout_seconds" :min="1" :max="600" />`（提交处无裁剪）
- 契约：`TestCreate.timeout_seconds` `maximum: 300`（实机 `timeout_seconds=301/400` → 400 `Input should be less than or equal to 300`）。
- 与声明冲突：修复报告 §M-08 写"timeout≤300"，实测未落地。
- 建议：`:max="300"`，并在 `submitCreate` 处 `Math.min(300, …)` 兜底。

#### N-M2 Mock 镜像真实性不足：11 个真实端点无 handler，且 Mock 的 `page_size` 上限（200）掩盖了 B-12

- 覆盖度（脚本比对，`docs/evidence/frontend_r2_gates/mock_vs_contract2.txt`）：契约 95 个 method 端点，Mock 覆盖 **81**；**契约有而 Mock 无 14**，其中前端实际会调用的：`POST /runtime-groups/{id}/members`（`RuntimeRegisterView.vue:82`、`RuntimeGroupsView.vue:45` 必调）；其余为 `DELETE/PATCH /profiles/*`、`GET /runtime-groups/{id}`、`GET /runtimes/{id}/state`、`/upgrade-readiness`、`GET /profile-artifacts/{id}`、`POST /operations/{id}/reconcile`、`POST /runtime-groups/{id}/publish`、`/maintenance/metrics`（多为当前未接线的前瞻能力）。
- 具体后果：Mock 模式下**注册向导选分组即失败**（`onUnhandledRequest:'bypass'` 直连网络 → 报错中断，后面的 enrollment/Token 步骤不再执行）。
- 根因：`mocks/helpers.ts:99` 把 `page_size` 上限写成 200（真后端 100），`paginate()` 不校验枚举/范围（如 `timeout_seconds`）。
- 建议：缺的 handler 补齐或显式 `passThrough`+注释；`paginate` 上限改 100 并复刻 `le`/`enum` 校验（宁可 Mock 拒绝，也不要 Mock 宽容）。

#### N-M3 修复报告/声明与事实不符 3 处（文档诚信）

| 声明 | 事实 |
|---|---|
| "tests/contract.test.ts 契约漂移护栏：前端端点集合 ⊆ 后端 paths" | **该文件不存在**（`tests/` 仅 8 个文件）；护栏实为 `src/api/contract.ts`（编译期路径集合 + 运行期 method/path 校验），且**不校验 query/body 取值域**，故未拦住 B-12/N-M1 |
| "M-08 tool_policy 去 deny_write、timeout≤300" | `deny_write` 确已移除；**timeout 仍 600**（N-M1） |
| "M-11 ArtifactOut 无 status → 按版本号+生效指针区分" | 契约 `ArtifactOut.status` 已存在且前端已在用；真正的问题是**发布路径错**（B-11），报告未提 |
| "生产包无 MSW（NO_MSW_IN_DIST）" | `dist/assets` 无 MSW ✓，但 `dist/mockServiceWorker.js` 随包发布（N-m1） |

> 说明：这些不是"造假"，多为报告滞后/核查口径不严（只按 assets 目录 grep、只核端点集合不核 URL/参数）。但复审必须以实测为准，故登记。

### 🟢 MINOR（6）

| 编号 | 问题 | 位置 | 建议 |
|---|---|---|---|
| N-m1 | 生产包根目录残留 `mockServiceWorker.js`（9,666 B，无 register 调用，无实际攻击面） | `public/mockServiceWorker.js` → `dist/` | 构建时剔除（自定义 `closeBundle` 或 `publicDir` 白名单），使"生产包无 MSW"成立 |
| N-m2 | **两个** request 拦截器重复注入 `Idempotency-Key`（一个用 `headers.set`，一个用下标赋值） | `client.ts:129-136` 与 `182-188` | 删除其一，避免后续维护误解 |
| N-m3 | Mock 专有伪端点 3 个：`GET /demo/roles`（[EXT]，前端零引用）、`GET /secrets/{id}`、`GET /config-templates/{id}`（后端无此路由，API 层已降级，故为死 handler） | `mocks/handlers/admin.ts:233`、`resources.ts:654`、`config.ts:219` | 删除或标注 `[EXT]` 且不得被业务调用，避免"Mock 假装能力"的观感 |
| N-m4 | `profilesApi.updateArtifact` 指向不存在的 `PATCH /profile-artifacts/{id}`（实机 405），当前**零调用** | `profiles.ts:29-31` | 删除或改为 `PATCH /profiles/{pid}/artifacts/{aid}`（先确认契约是否需要） |
| N-m5 | 构建告警：`stores/auth.ts`、`router/index.ts` 动态 import 与静态 import 并存，动态拆包失效 | `client.ts:153`、`stores/auth.ts:65,75` | 401 处理改用事件/callback 注入，解除 `client → stores → router` 三角 |
| N-m6 | `JobProgressPanel` 的「续期轮询」按钮在 `!terminal` 时**恒显示**（并非仅在轮询耗尽时） | `JobProgressPanel.vue:91` | 条件改为 `pollsUsed >= 上限`（或 `polling === false && !terminal`） |

---

## 6. Mock 镜像真实性核对（专项）

**方法**：脚本解析 `src/mocks/handlers/*.ts` 的 `http.<method>(\`${API}/…\`)` 与 `openapi.json` 的 path+method 集合，参数占位归一化后比对；再对 6 个端点的**响应形状**做人工对照。

| 端点 | Mock 响应 | 契约 | 结论 |
|---|---|---|---|
| `POST /auth/login` | `{data:{user:toMeOut(user),expires_at,csrf_token}}`，并补写 `fa_session`/`fa_csrf` Cookie | `LoginOut{user:MeOut,csrf_token,expires_at}` | ✅ 镜像正确（Cookie 补写有注释说明为 SW 限制，仅 Mock 层） |
| `GET /secrets` | `SecretOut{configured,fingerprint,…}`，`value:null` | 同 | ✅ |
| `POST /runtimes/{id}/operations` | 校验 `operation_type`，建 Operation 并推事件 | `OperationCreate{operation_type,params}` | ✅ |
| `GET /runtimes/{id}/metrics` | 平铺 `PageEnvelope[MetricOut]` | 同 | ✅ |
| `GET /runtimes/{id}/tests` / `POST` | per-runtime 列表；创建校验 level/policy | `TestCreate{level,mode,…,timeout_seconds≤300,…}` | ⚠️ 未复刻 `timeout_seconds` 上限（宽容） |
| `GET /audit-events/export` | `format=json` 信封 + `format=csv` 裸文本，列序对齐 `governance.py` | 同 | ✅（超出平均水平） |
| 分页 | `paginate()` 上限 **200** | 后端 `le=100` | ❌ **上限不一致，直接掩盖 B-12** |
| 端点集合 | 84 个路由 | 95 个 | ⚠️ 缺 14（含 `POST /runtime-groups/{id}/members`，业务必调）；多 3 个伪端点 |

**结论**：Mock 已从"按前端想象写"改为"按契约写"，方向正确且大部分镜像准确；但**边界条件（上限/枚举）与端点完整性仍未与后端对齐**，而这正是本轮两个 BLOCKER 得以逃逸的直接原因。

---

## 7. 降级诚实性核对（专项）

| 后端缺口 | 前端降级形态 | 是否"显式" | 是否有 mock 假装 |
|---|---|---|---|
| `/overview` | `overviewApi.get()` 抛 `CapabilityUnavailableError`；视图改真实端点聚合 + 单卡片降级 + 采样口径说明 | ✅ | ✅ 无 |
| `/runner-policy/*` | 表单 `disabled` + 顶部「后端能力未就绪」横幅 + 按钮文案标注 | ✅ | ✅ 无（Mock 无该路由） |
| provider `:test-connection` | 按钮 `disabled` + tooltip | ✅ | ✅ 无 |
| MCP 工具级测试 | 入口降级提示；`/discover` 已接线 | ✅ | ✅ 无 |
| backup `:restore` | 按钮 `disabled` + tooltip 指明端点名 | ✅ | ✅ 无 |
| 全局 `GET /tests`、`:cancel` | API 层抛降级错误；取消按钮禁用 | ✅ | ✅ 无 |
| `/nodes/{id}/operations` | API 层抛降级错误 | ✅ | ✅ 无 |
| 浏览器事件 `/ws/events` | 默认不连接，轮询为权威通道；仅 `VITE_WS_URL` 显式配置启用 | ✅ | ✅ 无 |
| `sampling_note` | 前端静态口径文案（明示"P95 由后端按桶聚合"） | ✅ | — |
| lean 输出缺字段（docker/containers/capacity/tags/components/connection_status） | 文案「未上报」/由 `secret_configured` 推导 | ✅ | ✅ 无 |
| 审计 `detail/before_sha256/after_sha256` | 抽屉明示「无变更详情」 | ✅ | — |

**结论**：降级诚实性**本轮表现良好**——没有发现"Mock 假装能力"的情况（唯一沾边的是 3 个死 handler 与 Mock 分页上限，已列 N-M2/N-m3）。B-08 的失败不是降级不诚实，而是被 B-12 的请求参数击穿。

---

## 8. vue-tsc `'.value'` 幻影错误 workaround 验证（专项）

开发方声明：按 `vuejs/language-tools#6322` 处理，**未降级**。审查方做了三件事：

1. **确认版本未降级**：`vue-tsc 3.3.14` + `typescript 5.9.3`（`node_modules` 实读），`npm run build` 内含 `vue-tsc --noEmit` 且 EXIT=0。
2. **确认 issue 属实**：官方 issue 标题即 *"vue-tsc 3.3.14: `//` in a template attribute value produces invalid codegen and breaks dot-value narrowing (TS2339 "Property 'value' does not exist")"*。
3. **最小复现（本轮亲自做）**：在 `scratch/tcprobe/` 建 4 个探针 SFC，用仓库内 `vue-tsc 3.3.14` + `element-plus/global` 类型跑 `--noEmit`：

| 探针 | 模板写法 | 结果 |
|---|---|---|
| `A_slashes.vue` | `<el-input v-model="form.endpoint" placeholder="http://127.0.0.1:9100/mcp（开发期 Mock）" />` | ❌ `TS2339: Property 'value' does not exist on type '{ endpoint: string }'` |
| `B_plain.vue` | 同结构，`placeholder="plain placeholder"`（无 `//`） | ✅ 0 error |
| `C_bound.vue` | 同结构，`:placeholder="PH"`（常量含 `//`，在 script 内） | ✅ 0 error |
| `ProbeEl.vue` | 同文件内含带 `//` 静态属性 + 后续 `el-input-number` | ❌ 该属性**及其后**元素一起报 `.value` 幻影（印证"codegen 损坏"会污染整个文件后续节点） |

**结论**：workaround **属实且必要**，处置方式（静态 URL 文案移入 script 常量、`:placeholder` 绑定）是正确规避，且**没有把类型检查降级或放宽**——第 1 轮 M-01 的结论已被推翻并闭环。

---

## 9. 亮点（本轮新增/保持）

1. **契约层真正落地**：`types.ts` 全面改为 `S['XxxOut']` 从 generated schema 派生；`contract.ts` 用"路径集合类型断言 + 运行期 method/path 校验"做漂移护栏，比只在文档里写契约强得多。
2. **降级纪律**：11 类后端缺口一律"页面保留 + 按钮禁用 + 明示原因"，未出现"Mock 假装"（第 1 轮的最大隐患已消除）。
3. **实机探针友好**：错误信封统一 `{error:{code,message,details},request_id}`，400/403/404/405 语义清晰，本轮的快速取证直接受益。
4. **有界轮询 + 可续期 + WS 退避/心跳/引用计数**（M-15）达到生产可用水准。
5. **审计导出镜像后端双形态**（json 信封 / 裸 CSV，列序对齐 `governance.py`）——Mock 与后端一致性做得比多数同类项目细。
6. **测试从"纯函数自证"升级为"契约+回归"**：166 用例覆盖平铺信封、幂等键、契约护栏、MeOut 扁平会话恢复等第 1 轮的失分点。

---

## 10. 总结与放行条件

### 10.1 总体判断

- 第 1 轮的 **10 BLOCKER / 2 CRITICAL** 已实质修复（8 项 BLOCKER 完全闭环、2 项有明确残留），修复深度到位，工程能力明显提升；
- 但本轮**又发现 2 个同类型 BLOCKER**（路径拼装错误、分页参数越界），**均在真实后端上 100% 复现**，且都是"接上真后端才会暴露、Mock 下看不出来"的缺陷——说明"以契约文件驱动 + 实机冒烟"的闭环还差最后一步；
- 因此本轮结论：**approved = false**。

### 10.2 放行前必须完成（阻塞项，改动量很小）

| 优先级 | 项 | 改动 |
|---|---|---|
| P0 | **B-12** 分页上限 | 16 处 `page_size: 200` → ≤100；建议 `apiList` 内 `Math.min(100, page_size)` 兜底 + 单测 |
| P0 | **B-11** Artifact 发布路径 | `profiles.ts:28` 改为 `/profiles/${profileId}/artifacts/${artifactId}:publish` |
| P1 | **N-M1** 测试超时 | `:max="600"` → 300，提交处兜底 |
| P1 | **N-M2** Mock 对齐 | `paginate` 上限 100 + 复刻 `le`/`enum`；补 `POST /runtime-groups/{id}/members` handler |
| P2 | **N-M3** 报告更正 | 修正"tests/contract.test.ts""timeout≤300""ArtifactOut 无 status""生产包无 MSW"四处表述 |

### 10.3 建议（不阻塞放行）

1. 在 `tests/` 增加**端点级契约测试**：遍历 `api/modules` 的 (method, path) 断言命中 `openapi.json`，并对 `page_size`/`timeout_seconds` 等带 `maximum/minimum/enum` 的参数做取值域断言——本轮的 2 个 BLOCKER 都能被这类测试直接拦住。
2. 修完 P0/P1 后，用本报告附带的探针脚本（`docs/evidence/frontend_r2_live_probe/README.md`）重跑 8 个页面的一次"登录 → 列表 → 下拉 → 发布"冒烟，再提请第 3 轮复审。
3. 把 `docs/evidence/frontend_r2_live_probe/` 作为后续"前端 ↔ 真后端"回归的最小用例集沉淀。

---

## 附录：本轮证据清单

| 类别 | 路径 |
|---|---|
| 三门禁与静态比对原文 | `docs/evidence/frontend_r2_gates/`（build.txt、vitest.txt、lint.txt、tcprobe*.txt、mock_vs_contract2.txt、front_vs_contract.txt、pagesize.txt、page_size_gt100_sites.txt） |
| 实机契约探针原始响应（26 份 + 索引） | `docs/evidence/frontend_r2_live_probe/`（README.md 为索引） |
| vue-tsc 幻影错误最小复现 | `frontend/flash-agent-frontend/scratch/tcprobe/`（A_slashes/B_plain/C_bound/ProbeEl + tsconfig；未跟踪，不入库） |
| 审查脚本 | `…/scratch/r2/{dump_openapi,dump_schemas,dump_paths,dump_params,dump_page,cmp_mock2,cmp_front,pack_evidence,pack_gates}.py` |

*审查人：frontend_reviewer（前端代码审查工程师）· 本轮**只审查、未修改任何业务代码**；未创建修复任务；未 push。报告同步落盘 `docs/code_review_report_20261119_2.md` 并复制到前端仓库 `docs/` 本地提交（未推送）。*
