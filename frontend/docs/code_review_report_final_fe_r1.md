# FlashAgent 前端 · 交付前终审核验 R1（DEF-016 密钥引用展示）

- 审查人：frontend_reviewer（独立会话；本卡前序 3 次平台崩溃，按 lead 指令从头独立复验）
- 审查时间：2026-11-22（UTC）
- 审查对象：`frontend/flash-agent-frontend`，基线 `c38054f` 之后 3 个 commit，HEAD `434689c`
  - `4a3387f` fix(DEF-016): 契约重生成 + `secretsApi.referrers(id)` + `SecretReferrer(s)` 类型别名
  - `67e9165` fix(DEF-016): 展开行双区块如实展示绑定+配置引用，两来源皆空才可安全删除（fail-closed）；mock 同源镜像 409 `SECRET_IN_USE`；+20 用例
  - `434689c` docs(DEF-016): 工程日志 + 三门禁/探针/变异/真实后端浏览器冒烟证据归档（纯文档）
- 工作树状态：干净（`git status --short` 空）；审查只读，未改动任何业务代码

## 1. 结论

**approved = true**

| 级别 | 数量 | 说明 |
| --- | --- | --- |
| BLOCKER | 0 | — |
| MAJOR | 0 | — |
| MINOR | 4 | 性能/计数语义/契约保真/排障信息，均不影响本次交付行为 |
| INFO | 4 | 记录性（含 2 条环境工件） |
| security_issues | 0 | 无 XSS、无硬编码凭据、无明文落日志 |

DEF-016 缺陷（「仅配置引用被说成无绑定可安全删除」的纯显示误导）**修复有效且在真实后端 + 真实浏览器上成立**；fail-closed「未知」在强制查询失败的实测下成立。

## 2. 验证方法：不采信实现方自报

实现方证据（`docs/evidence/def016/*`、`docs/repair_log_frontend_20261122_def016.md`）只作线索阅读，**下列结论全部来自本轮自建实例与亲跑**：

| # | 独立验证 | 方式 | 结果 |
| --- | --- | --- | --- |
| A | 契约核对 | 解析项目级 `docs/contracts/openapi.json` → 统计 path+method、`SecretReferrerOut/SecretReferrersOut` 必填字段、`/secrets/{id}/referrers` 方法；与 `contract-routes.ts` 对照；两副本 sha256 | 82 paths / **108** path+method；referrers 仅 GET；两副本 sha256 **97571543…** 完全一致；`routes` 文件含该路径 |
| B | 生成物可复现 | 亲跑 `npm run generate:api-types` + `npm run generate:contract` | 均 EXIT=0，**`git status --short` 空、`git diff` 空**（生成物逐字节可从契约复现，非手改） |
| C | mock 与后端语义 | 逐行比对 `computeSecretReferrers()` 与后端 `secret_service.secret_referrers()/list_referrers()/delete_secret()`；权限比对 `routes/secrets.py` 的 `require_global` | 扫描顺序 provider→mcp→channel、排序键 `(类型序, name, resource_id)`、404 `SECRET_NOT_FOUND`、409 先绑定后引用、`SECRET_IN_USE` + `details={bindings}` / `{references, references_count}` **逐条一致**；读权限 `secrets:read`、删权限 `secrets:write` 与后端一致 |
| D | 真实后端 HTTP | 自建隔离实例：alembic 0001→0006 + bootstrap，`127.0.0.1:18100`；**全部种子走真实 API**（2 secret + 1 channel 经 `POST /channels` 绑定 `secret_ref_id`） | wecom 密钥 `references_count=1`（channel wecom-bot）；unused 密钥 `0` |
| E | 真实浏览器（真实后端模式） | Chrome 打开 `127.0.0.1:5173`（`VITE_USE_MOCK=false`），登录 admin → `/secrets` | 列表引用数列 `1 / 0`；展开双区块、409 警示、安全删除提示、真实点击删除 409 文案、删除成功路径、fail-closed 全部如实（逐字见 §4 与 `docs/evidence/def016-review-r1/browser_evidence.md`） |
| F | 变异测试（独立副本，杜绝污染真实树） | 复制 `src/tests/scripts/package.json/vite.config.ts/.env` + symlink `node_modules`，基线 20/20 绿后注入 3 个变异 | M1 还原「删除守卫只看绑定」→ **1 红**；M2 还原「只看绑定即可安全删除」→ **2 红**；M3 referrers 恒空 → **7 红**。守卫确证有效 |
| G | 三门禁亲跑 | `npm run build` / `npx vitest run` / `npx eslint .`（输出重定向，只读 tail） | build **EXIT=0**（vue-tsc+vite，bundle 12.74s）；vitest **336 passed / 18 files**，EXIT=0；eslint **EXIT=0，零 finding**（仅 2 行 npm notice） |
| H | 生产包 | 检查 `dist/assets/*.js` 是否含 MSW；读 `dist/build-meta.json` | 无 `setupWorker/msw` 命中；`commit=434689c…`、`branch=main`、`dirty=false` |
| I | 审批主流程冒烟 | 真实浏览器打开 `/channels/{id}/approvals` | 页面正常挂载、路由与表格渲染、状态筛选在位；列表 409 `CHANNEL_RUNTIME_NOT_FOUND`（新库无 Runtime，环境工件），错误原样展示 + 重试 |

## 3. 核销表 — DEF-016 前端声明（12 项）

| # | 核验点 | 期望 | 实测证据（本轮） | 判定 |
| --- | --- | --- | --- | --- |
| 1 | referrers 端点契约 | `GET /api/v1/secrets/{secret_id}/referrers`，200 `DataEnvelope[SecretReferrersOut]` | 契约 108 条 path+method 含该 GET；`openapi.d.ts` 的 `SecretReferrersOut{secret_id,references,references_count}` 与 `SecretReferrerOut{resource_type∈provider\|mcp\|channel,resource_id,name}` 必填全中（A） | 核销 |
| 2 | 生成物非手改 | 契约变更后重新生成 | `generate:api-types` / `generate:contract` 重跑后 diff 为空（B） | 核销 |
| 3 | 类型别名接 WIRE schema | `SecretReferrer(s) = S['SecretReferrerOut'/'SecretReferrersOut']` | `src/api/types.ts:357-362` 逐字指向生成 schema，未自行改写字段 | 核销 |
| 4 | mock 契约形状一致 | 信封/键形/枚举一致 | 测试 `secretReferrers.test.ts` 断言键集合 `['data','request_id']`、`['references','references_count','secret_id']`、每条 `['name','resource_id','resource_type']`，3 用例绿 | 核销 |
| 5 | mock 排序/权限/错误码一致 | 类型序→name→id；读 `secrets:read`；404 `SECRET_NOT_FOUND`「密钥不存在」 | 与后端 `list_referrers()`/`routes/secrets.py` 逐条对齐（C）；测试实测 `sec-provider` 两条按 name 升序、类型序优先于 name、404 文案逐字 | 核销 |
| 6 | 删除守卫同源（先绑定后引用） | 409 `SECRET_IN_USE`，`details.references` 与 GET 逐条一致 | mock 分支顺序与后端 `delete_secret()` 相同；测试断言 `details.references == GET references`、`details.bindings=2` 优先分支 | 核销 |
| 7 | 展开行双区块如实展示 | 显式绑定 + 配置引用分区展示，明细含类型/名称/ID | 真实后端实测 DOM：`显式绑定（0）/无显式绑定/配置引用（1）/Channel/wecom-bot/a279d840-…`（E、§4.1） | 核销 |
| 8 | 两空才「无引用，可安全删除」 | 任一来源非空 → 警示 409，不给 safe 提示 | wecom 行 `safe-delete-hint=false`、`in-use-hint` 文案为「该密钥仍被引用，删除将被服务端拒绝（409）…」；unused 行才出现「无引用，可安全删除」 | 核销 |
| 9 | fail-closed「未知」 | 任一查询失败 → 未知 + 错误提示，绝不宣称可安全删除 | 真实浏览器内仅让 `/referrers` XHR 失败：列显示 `未知`、展开头 `配置引用（?）`、正文 `配置引用未知`、`refs-error-hint`=「引用查询失败，无法确认是否可安全删除：配置引用查询失败」、`safe-delete-hint` 计数 0；另一行（绑定查询失败分支）由用例覆盖 `全部未知` | 核销 |
| 10 | 删除 409 如实展示 | 逐字后端 message，密钥仍在列表，并刷新引用 | 真实点击：toast=`密钥仍被 Provider / MCP / 通道引用，先解除引用再删除`（与后端逐字一致）；`wecom.bot.secret` 仍在；uvicorn 日志显示 409 后 `GET /secrets` + `GET /secret-bindings` + 2×`/referrers` 全部 200（自动 reloadAll） | 核销 |
| 11 | 删除成功不回归 | 无引用密钥可删，列表刷新 | toast=`已删除`；列表不再含 `unused.demo.key`，`wecom.bot.secret` 仍在（E） | 核销 |
| 12 | mock 同源镜像（删除路径旧码修正） | 旧 `IN_USE/NOT_FOUND` → `SECRET_IN_USE/SECRET_NOT_FOUND`，mock 不再「允许删除被引用密钥」 | mock 删除分支改写；视图 409 判定改为 `SECRET_IN_USE`（`SecretsView.vue:233`），旧 `IN_USE` 分支删除 | 核销 |

补充：`docs/evidence/def016/*` 中实现方自报的「20 例、变异 2 红、真实浏览器断言」与本轮独立实测方向一致（用例数 336−316=20、变异在更强的 M3 下 7 红），未发现夸大。

## 4. 实测摘录（逐字）

### 4.1 真实后端 · 展开行
```
显式绑定（0）
无显式绑定
配置引用（1）
资源类型 / 名称 / 资源 ID
Channel / wecom-bot / a279d840-636c-430a-a44d-b645f41e7ff6
该密钥仍被引用，删除将被服务端拒绝（409）；请先解除绑定/引用
```
```
显式绑定（0）
无显式绑定
配置引用（0）
无配置引用无引用，可安全删除
```

### 4.2 fail-closed（强制 referrers 500）
```
显式绑定（0）
无显式绑定
配置引用（?）
配置引用未知
引用查询失败，无法确认是否可安全删除：配置引用查询失败
```
`{safe: 0, err: 1, count: "未知"}`

### 4.3 删除 409（后端日志）
```
DELETE /api/v1/secrets/f4618224-… 409 Conflict
GET /api/v1/secrets?page=1&page_size=20 200
GET /api/v1/secret-bindings?page=1&page_size=100 200
GET /api/v1/secrets/f4618224-…/referrers 200
GET /api/v1/secrets/2673aa49-…/referrers 200
```

## 5. 新发现问题

### 🟢 MINOR

**M-1｜每页 N 条密钥产生 N 次 referrers 请求（无批量端点）**
- 位置：`src/views/SecretsView.vue:80-91`（`loadReferrers`，`Promise.allSettled(rows.map(...))`）
- 描述：`page_size=20` 时挂载/翻页各发 20 个 `GET /secrets/{id}/referrers`（实测 2 条密钥即 2 个，见 §4.3）。
- 影响：首屏多 20 个往返（浏览器按 host 限 6 并发）、后端多 60 条 `select`；数据量大时首屏「引用数」列从 `…` 变为数字的延迟上升。功能正确性不受影响（fail-closed 保证不会误报可删）。
- 修复建议：改为展开时按需加载（`@expand-change` 里查一次并缓存），或后端补批量端点。当前契约无批量端点，记录不阻塞。

**M-2｜「引用数」合计可能重复计数同一资源**
- 位置：`src/views/SecretsView.vue:120-126`（`totalRefCount = bindingsOf(row).length + refs.references_count`）
- 描述：同一资源若同时存在显式 `SecretBinding` 且 `secret_ref_id` 指向该密钥，会被计两次（后端两套数据确实可并存：`SecretBinding` 表与 `secret_ref_id` 列相互独立）。
- 影响：数字偏大（判定「有引用」仍正确，`>0` 不受影响），用户可能对「3 处引用」实际只有 2 个资源产生困惑。
- 修复建议：按 `(resource_type, resource_id)` 去重后再计数，或列头文案改为「绑定+引用合计」。

**M-3｜mock 删除返回 200 `{ok:true}`，契约是 204 无内容；前端类型不符**
- 位置：`src/mocks/handlers/resources.ts:1446`（`return ok({ ok: true }, ctx.requestId)`）；`src/api/modules/secrets.ts`（`remove: apiDelete<{ ok: boolean }>`）
- 描述：契约 `DELETE /api/v1/secrets/{secret_id}` 只有 204（本项目已实测真实后端返回 204，浏览器删除成功）；mock 返回 200 + body，`apiDelete<{ok:boolean}>` 的类型也与 204 不符（运行时 `unwrap('')` 不报错，故未被发现）。
- 影响：仅 mock/类型层保真度；生产路径已实测正常。若后续有代码读取 `remove()` 的返回值会拿到 `undefined`。
- 修复建议：mock 改为 204 空体；类型改 `apiDelete<void>`，并在用例中断言 204。

**M-4｜409 分支丢失 request_id**
- 位置：`src/views/SecretsView.vue:234`（`ElMessage.error(e.message)`）
- 描述：其余错误路径走 `errorMessage(e)` → `ApiError.userMessage`（带 `request_id`），唯 409 分支为了逐字展示后端文案退化为 `e.message`。
- 影响：用户报障时缺少 request_id 关联审计；文案本身正确。
- 修复建议：`ElMessage.error(e.userMessage)`（`userMessage` 即 `message + （request_id: …）`，仍逐字包含后端 message）。

### ℹ️ INFO

**I-1｜失败态三处措辞不一致**：展开区标题「配置引用（?）」（`SecretsView.vue:113-116`）、正文「配置引用未知」、列表列「未知」。建议统一为「未知」（可及性/一致性，无功能影响）。

**I-2｜`canManage` 以 `secrets:read` 控制写操作按钮**（`SecretsView.vue:25`，用于新建/轮换/删除）。当前角色矩阵中 `SECRETS_READ` 只授予 `system_admin`（`shared/protocols/roles.py` 的 `_READ_ONLY` 不含 `SECRETS_READ`），故今日无用户可见影响；若将来给只读角色开 `secrets:read`，会出现「按钮可见但 403」。建议改为 `secrets:write`。

**I-3｜环境工件**：首轮以 `localhost:5173` 访问 `127.0.0.1:18100` 后端时登录 200 但后续 `/auth/me` 401（cookie 按主机名隔离 + SameSite，端口无关）。换同主机名 `127.0.0.1:5173` 后一切正常，非产品缺陷。

**I-4｜环境工件**：审批页列表 409 `CHANNEL_RUNTIME_NOT_FOUND`（本轮新库无 Runtime 绑定），页面如实展示后端错误 + 重试按钮，非 DEF-016 回归。

## 6. 亮点

- **fail-closed 设计完整**：加载中（`…`/「引用查询中…」）、单条失败、全局绑定失败三态均落到「未知」，`canSafelyDelete` 只在 `totalRefCount === 0` 时为真，从结构上杜绝了「查询没回来就当没引用」的旧缺陷复发。
- **删除守卫与查询同源在 mock 侧被显式建模**：`computeSecretReferrers()` 被 referrers 端点与 DELETE 共用（后端同设计），并用测试断言两侧 `references` 逐条相等——这是「UI 说有引用 ↔ 服务端 409」不再分歧的关键。
- **顺带修掉真实镜像偏差**：mock 的 `/secrets` 权限 `configs:read → secrets:read`、删除 `secrets:read → secrets:write`，与后端 `require_global` 对齐（旧 mock 让只读者也能删，属于会掩盖真实 403 的假绿灯）。
- **旧误导文案被测试钉死**：用例断言任何展开行不得再出现「无绑定，可安全删除」。
- **生成物可复现**：契约重生成后零 diff，类型层不是手抄。

## 7. 三门禁与产物（本轮亲跑）

| 门禁 | 命令 | 结果 |
| --- | --- | --- |
| 构建/类型 | `npm run build`（vue-tsc --noEmit && vite build） | EXIT=0，`✓ built in 12.74s` |
| 单测 | `npx vitest run` | EXIT=0，**336 passed / 18 files**（基线 316 + 新增 20） |
| 静态检查 | `npx eslint .` | EXIT=0，**零 finding** |
| 生产包 | grep dist/assets/*.js | 无 MSW；`build-meta.json`：`commit=434689cfaf90…`、`branch=main`、`dirty=false` |

## 8. 环境与清理

- 后端隔离实例 `127.0.0.1:18100`（scratch SQLite，用完即删）；前端 `vite 127.0.0.1:5173`（真实后端模式）。
- 变异副本位于 scratch（`.../def016/mut`，symlink `node_modules`），未触碰真实工作树；`git status` 收尾为空。
- 未 push 任何 commit。

## 9. 证据索引

- 本报告证据目录（仓库）：`docs/evidence/def016-review-r1/`
  - `gate_build.txt`、`gate_vitest.txt`、`gate_lint.txt`
  - `mutation_m1.txt`（1 红）、`mutation_m2.txt`（2 红）、`mutation_m3.txt`（7 红）、`mutation_baseline.txt`（20 绿）
  - `browser_evidence.md`（真实后端 + 浏览器逐字 DOM/日志）
- 实现方证据（仅线索引用）：`docs/evidence/def016/*`

## 10. 总结

DEF-016 前端交付满足验收：契约一致、mock 同源、真实后端 + 真实浏览器三条关键路径（有引用警示 / 两空可删 / 409 如实）与 fail-closed 分支全部实测成立，三门禁全绿、生产包无 MSW、审批页无回归。4 项 MINOR 均为性能与保真度改进，不阻塞发布；建议在下个迭代合并时顺带处理 M-1（懒加载）与 M-4（request_id）。
