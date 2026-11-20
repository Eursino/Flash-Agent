# FlashAgent Console Web 前端代码审查报告（第 3 轮 · 修复复审）

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 项目 | FlashAgent Console Web（Vue 3.5 + TS strict + Vite 7 + Pinia + Vue Router + Element Plus + MSW + vitest 4） |
| 仓库 / 分支 | `/opt/data/projects/flash-agent/frontend/flash-agent-frontend`（main，本地，未 push） |
| 复审基线 | 第 2 轮不通过于 `997fab2`；本轮验证 HEAD = **`34059ee6c1be4e77f8e2bbbeb93e6423f356fd81`**（4 个修复 commit：`2ff9ea8` → `163d4e9` → `74bf0bb` → `34059ee`），工作树仅 `?? scratch/` |
| 权威契约 | `docs/contracts/openapi.json`（**73 paths / 95 method 端点**，本轮脚本复核）+ 真实后端 `console/api/**` |
| 审查方式 | ① 逐文件静态审查（api 层 / mocks / views / 构建配置 / 测试）；② **独立复跑三门禁 + vue-tsc**；③ **真实后端实机探针 42 项**（自建脚本，临时库 + 独立 uvicorn 实例）；④ **浏览器 UI 实机巡检 18 条路由 + UI-08 发布全链路**（生产构建产物 → 真实后端）；⑤ **护栏变异测试 6 组**；⑥ **Mock 层行为测试 12 项**（jsdom 直连真实 handler）；⑦ 第 1 轮 4 处诚信更正逐条核对 |
| 审查日期 | 2026-11-20 |
| 审查结论 | ✅ **通过（approved = true）** — 11 项声明全部实机闭环；附 **1 个新 MAJOR（R3-M1，Mock 演示模式列表全空）** + 3 MINOR，见 §6 |

> 本轮性质：第 2 轮的 2 BLOCKER / 3 MAJOR / 6 MINOR **全部核销**，且开发方声明的"11 项全闭环"经独立实测成立。新发现问题只有 1 个 MAJOR，且**仅影响 MSW Mock 演示模式**（`.env` 默认 `VITE_USE_MOCK=true` 的开发者体验），**不影响真实后端生产路径**——故不构成放行阻断项，但演示/交付前必须修复（判定依据见 §8）。

---

## 2. 独立复跑（本轮亲自执行，原始输出）

证据落盘：`docs/evidence/frontend_r3/`（build.txt / vitest.txt / lint.txt / typecheck.txt / probe_r3.log / probe_results.json / mock_cov.txt / fe_vs_mock.txt / mutation_results.txt / README.md）

### 2.1 `npm run build`

```
vite v7.3.8 building client environment for production...
✓ 1796 modules transformed.
dist/assets/element-plus-BkT02ruZ.js   1,074.24 kB │ gzip: 338.64 kB
...
✓ built in 11.45s
BUILD_EXIT=0
```
✅ 通过。**无** circular / "dynamic import will not move" 告警（N-m5 闭环实证）；仅剩 chunk 体积告警（MINOR-5 已留档，预期可见）。

### 2.2 `npx vitest run`

```
 Test Files  9 passed (9)
      Tests  180 passed (180)
   Duration  4.41s
TEST_EXIT=0
```
✅ 与开发方声明（9 文件 / 180 用例）一致。

### 2.3 `npm run lint` / `npx vue-tsc --noEmit`

```
$ eslint .
LINT_EXIT=0            # 零输出 = 零 error 零 warning
TYPECHECK_EXIT=0       # 独立 vue-tsc --noEmit
```

### 2.4 生产产物 MSW 复查

```
$ ls dist                       ->  assets  index.html      # 根目录无 mockServiceWorker.js（N-m1 闭环）
$ grep -ril -e mockServiceWorker -e setupWorker -e msw dist/assets | wc -l   ->  0
```
✅ **"生产包无 MSW" 本轮严格成立**（第 2 轮 N-m1 的残留已消除）。

### 2.5 工具链

`vue-tsc 3.3.14` / `typescript 5.9.3`（沿用第 2 轮实读结论，本轮 `npx vue-tsc --noEmit` EXIT=0 复证）。

---

## 3. 11 项逐项核销表（实机证据）

> 环境说明：本轮自建**临时库** `scratch/r3/probe3.db`（`migrate_and_bootstrap.py` 0001→0005 全迁移）+ 独立 `uvicorn console.main:app @127.0.0.1:8199`，**未修改前后端任何代码**；探针脚本 `scratch/r3/probe_r3.py` 为 reviewer 自写（未复用开发方 `live_probe_r2_v2.py`）。结果 **42/42 PASS**（`probe_results.json` 中 `all_pass=true`）。

### 3.1 🔴 BLOCKER（2/2 闭环）

| 编号 | 声明 | 审查结论 | 实机证据 |
|---|---|---|---|
| **B-11** | 发布路径对齐 `/profiles/{pid}/artifacts/{aid}:publish` | ✅ **闭环** | 代码：`profiles.ts:44-45` 使用 `profileId` 拼装契约路径，旧参数 `_profileId` 已恢复。<br>实机：`POST /profiles/{pid}/artifacts/{aid}:publish` → **200**，`status:"published"`、`published_at` 非空（C3）；`GET /profile-artifacts/{aid}` 持久化为 published（C4）；`status=published` 过滤命中（C5）；**重复发布 → 200 幂等**（C6）；**旧臆造路径 `POST /profile-artifacts/{aid}:publish` → 405**（C7，证明已彻底不再使用）；`PATCH /profile-artifacts/{aid}` → 405（C8，N-m4 删除正确）。<br>UI：生产构建 + 真实后端，`编辑 → 保存为新草稿（POST …/artifacts 201）→ 点击发布 → 确认 → 「v2 已发布」，表格变为 `v2 已发布`，零 JS 错误`。 |
| **B-12** | 全部 page_size ≤100（apiList 截断 + apiListAll + 16 调用点 + mock 镜像 400） | ✅ **闭环（四层俱备）** | ① **契约层**：`MAX_PAGE_SIZE = 100`，`apiList` 超限截断 + `console.warn`（`client.ts:192-216`）；② **全量层**：新增 `apiListAll` 按 100/页逐页取全（`MAX_LIST_PAGES=100` 安全上限，超限告警）；③ **调用点层**：`grep` 全仓 `page_size` 字面量——**0 处 >100**（仅测试用例内 200/0 用于断言拒绝）；`git diff 997fab2..34059ee` 显示 12 行 `page_size: 200` 全部改为 100，另有 `OverviewView SAMPLE_LIMIT 200→100`、`profiles.artifacts` 改 `apiListAll`；④ **Mock 层**：`paginate()` 上限 100，超限/非整数/0 → 抛 400 `VALIDATION_ERROR`（`helpers.ts:98-130`）。<br>**实机（最硬证据）**：契约中**全部 18 个**带 `page_size` 的列表端点逐个测 100/101 —— **18/18 端点 `page_size=100 → 200`、`page_size=101 → 400 "Input should be less than or equal to 100"`**（含 `artifacts`、`metrics`、`tests`、`audit-events`、`backups` 等第 2 轮未测端点）。<br>**UI**：18 条路由逐页巡检，59 次 API 调用 **0 个 ≥400**（第 2 轮此场景会大面积 400 空表）。 |

### 3.2 🟡 MAJOR（3/3 闭环）

| 编号 | 声明 | 审查结论 | 实机证据 |
|---|---|---|---|
| **N-M1** | 超时三层 ≤300 | ✅ **闭环（三层全在）** | ① `LIMITS.TEST_TIMEOUT_MAX = 300`（`validation.ts:36`，`validateTestTimeout` 使用）；② 表单 `:max="300"`（`TestCenterView.vue:281`，无残留 `:max="600"`）；③ 提交兜底 `Math.min(300, Math.max(1, round(...)))`（`:109`）。<br>**实机**：`timeout_seconds=300 → 202`（接受）；**301 → 400** `less than or equal to 300`；**600 → 400** 同。Mock 侧同样镜像 400（jsdom 行为测试通过）。 |
| **N-M2** | mock members handler 镜像后端 | ✅ **闭环** | 代码：`resources.ts:329-375` 注册 POST/DELETE `/runtime-groups/:id/members`，`validateMemberIds` 复刻 `string[]` / `minItems 1` / `maxItems 200`，违例 **400**（非 422），404 `GROUP_NOT_FOUND`，返回 `{added, already_member, missing}` / `{removed}`，并双向同步 `member_ids/member_count/group_ids`。<br>**真实后端实机（E1-E8）**：add 200 形状一致 / 重复 add → `already_member` / 不存在 id → `missing` / 空数组 → **400 too_short** / 非数组 → **400 list_type** / 不存在分组 → **404 GROUP_NOT_FOUND** / remove → 200 `{removed:1}` / DELETE 空数组 → 400。<br>**Mock 侧行为测试（reviewer 自建，直连真实 handler）12/12 通过**，逐条与上述实机结果一致。 |
| **N-M3** | fix_report 4 处不实表述已诚信更正 | ✅ **更正属实** | 见 §4 逐条核对。 |

### 3.3 🟢 MINOR（6/6 闭环）

| 编号 | 审查结论 | 证据 |
|---|---|---|
| N-m1 | ✅ 修复 | `vite.config.ts` 新增 `stripMockServiceWorker()`（`apply:'build'` + `closeBundle` 删除）；本轮独立 build 后 `dist/` **仅** `assets/ index.html`，无 worker |
| N-m2 | ✅ 修复 | `client.ts` 仅剩一处幂等键注入（`:129-136`，`headers.set`），旧重复拦截器已删除并留注释（`:185`）；`apiPost` 的 `opts.idempotencyKey` 为显式覆盖，语义不同 |
| N-m3 | ✅ 修复 | 3 个死 handler 均已删：`GET /demo/roles`（admin.ts 仅留注释）、`GET /secrets/{id}`、`GET /config-templates/{id}`（grep 零命中）；契约内 `DELETE /secrets/{id}` 保留正确 |
| N-m4 | ✅ 修复 | `updateArtifact` 全仓零命中；仅保留契约存在的 `getArtifact`（`GET /profile-artifacts/{id}`） |
| N-m5 | ✅ 修复 | `client.ts` 改 `setSessionExpiredHandler` 回调注入（`:140-144`），stores/auth 注册；**本轮 build 无任何 circular / dynamic-import 告警（0 条）** |
| N-m6 | ✅ 修复 | `v-if="!terminal && !polling"`（`JobProgressPanel.vue:92`），仅轮询耗尽且未终态显示续期 |

### 3.4 核销汇总

**11/11 全部闭环**（B-11、B-12、N-M1、N-M2、N-M3、N-m1~N-m6），且均为"代码 + 实机/行为测试"双证据，非仅文档自述。

---

## 4. 诚信核对（专项）

### 4.1 `fix_report_frontend_r1.md` 4 处更正是否如实

| 更正编号 | 声明原文（第 1 轮） | 更正后表述 | 核查结论 |
|---|---|---|---|
| N-M3① | "tests/contract.test.ts 契约漂移护栏" | 更正为：该文件从未存在，护栏实为 `src/api/contract.ts`，且只校验 method+path、不校验取值域，故未拦住 B-12/N-M1 | ✅ **如实**。`tests/` 现 9 文件，无 `contract.test.ts`；`contract.ts` 只做路径集合断言；r2 已补 `contractParams.test.ts`（参数取值域） |
| N-M3② | "M-08 timeout≤300" | 更正为：第 1 轮**未落地**（表单仍 600、提交无裁剪），r2 才修 | ✅ **如实**。第 2 轮我在 `997fab2` 上实测 `:max="600"`；本轮已在 `:281` 看到 `:max="300"` |
| N-M3③ | "M-11 ArtifactOut 无 status" | 更正为：status 早已存在并在用，真问题是发布路径错（B-11） | ✅ **如实**。契约 `ArtifactOut.status` enum[draft,published]；实机发布链路返回该字段 |
| N-M3④ | "生产包无 MSW（NO_MSW_IN_DIST）" | 更正为：口径不含 `dist/` 根 worker 残留（N-m1），r2 已剔除 | ✅ **如实**。更正同时落在 §一 证据表 C-01 行与 M 表 C-01 行两处，口径说明清楚 |

**结论**：4 处更正均为**逐条 inline 更正 + 索引**，未删除原文、未美化历史，属规范的做法；且更正内容与代码/契约事实完全一致。

### 4.2 `fix_report_frontend_r2.md` 逐条状态抽查（11 项 + 门禁 + 实机）

| 抽查项 | 报告声明 | 代码/实测事实 | 一致？ |
|---|---|---|---|
| 三门禁 180 用例 / 9 文件 | 全绿 | 本轮独立复跑 180/180、9 文件、build/lint/typecheck EXIT=0 | ✅ |
| B-11 实机"草稿→发布 200，旧路径 405" | 通过 | 本轮独立复现 C1/C3/C6/C7 完全一致 | ✅ |
| B-12 "16 个列表路径 + page_size 100→200、200→400，共 32 项" | 全 PASS | 本轮扩到 **18 个端点 × 2 = 36 项全 PASS**（口径更严，结论一致） | ✅（口径差异已注明） |
| N-M1 "超时三层 300；实机 300→202、600→400" | 完成 | 三层代码齐备；实机 300→202、301/600→400 | ✅ |
| N-M2 "members 违例 400（非 422，console/api/errors.py:119）" | 完成 | 实机空数组/非数组均 400；后端 `RequestValidationError→400` 行为一致 | ✅ |
| N-m1 "dist 根仅 assets+index.html" | 完成 | 本轮独立 build 后同样成立 | ✅ |
| N-m5 "循环/动态导入告警 0" | 完成 | 本轮 build 日志 0 条此类告警 | ✅ |
| 探针 "49/49 PASS" | 全过 | 我自建脚本得到 42 项用例（覆盖不同/更广），全部 PASS；未发现与"49/49"矛盾之处 | ✅（脚本不同，非同一断言集） |
| "新增 tests/contractParams.test.ts 14 例" | 有 | 文件存在，14 用例，变异测试证明有拦截力 | ✅ |

**结论**：`fix_report_frontend_r2.md` 的逐条状态与代码事实一致，**未发现新的不实表述**（第 2 轮 N-M3 的问题已纠正且未复发）。

### 4.3 需要点名的口径问题（不影响结论）

1. **"mock 镜像后端"的范围被窄化**：报告把 N-M2 表述为"mock 镜像"完成，但镜像只核了 members 端点与 paginate 上限，**未核列表信封**——这正是新 MAJOR（R3-M1）逃逸的原因（详见 §6.1）。
2. 报告写"API 探针 49/49"，未说明断言集；其覆盖面（16 个列表路径）低于契约实际 18 个列表端点。本轮已补齐，**不构成不实**。

---

## 5. 护栏有效性（变异测试，专项）

`scratch/r3/mutation_test.py`：在仓库**副本**（`scratch/r3/mut_*`，未触碰原仓库任何文件）注入违规后运行 `tests/contractParams.test.ts`：

| 变异 | 期望 | 实测 |
|---|---|---|
| views 注入 `page_size: 200` | 静态扫描用例失败 | ✅ 1 failed（"源码静态扫描…≤100"） |
| `publishArtifact` 改回 `/profile-artifacts/{aid}:publish` | B-11 用例失败 | ✅ 1 failed（"实际发出的请求命中契约路径"） |
| 表单 `:max="600"` | N-M1 用例失败 | ✅ 1 failed |
| 删除 mock members POST 注册 | N-M2 用例失败 | ✅ 1 failed |
| `page_size: 250` 字面量 | 静态扫描失败 | ✅ 1 failed |
| `page_size` 经 `ref(250)` 间接传入（无字面量） | 静态扫描**看不到** | ⚠️ 14/14 仍全绿 → **盲区**（R3-m1） |

**结论**：护栏**真实有效**（4 个历史缺陷形态均可被直接拦截），非"自证式测试"。盲区存在但被 `apiList` 运行期 `Math.min(100)` 兜底覆盖（行为测试通过），风险可控。

---

## 6. 新发现问题（本轮新增，分级）

### 🟡 MAJOR（1）

#### R3-M1 【Mock 演示模式】列表信封与真实后端不同构 → Mock 模式下**所有列表页全空**

- **位置**：`src/mocks/helpers.ts:11-13`（`ok()` 统一包 `{data, request_id}`）× 全部列表 handler 的 `return ok(page, requestId)`（13 处：`resources.ts` 10、`config.ts` 2、`admin.ts` 1、`ops.ts` 1） vs `src/api/client.ts:201-216`（`apiList` 按 **B-01 契约**读**平铺** `items/total/page/page_size`）。
- **事实链（三条独立证据）**：
  1. 真实后端 `GET /api/v1/runtimes?page_size=100` → `{items,total,page,page_size,request_id}`（**平铺**，本轮实机记录 + 契约 `page()` 定义）；
  2. 浏览器 Mock 模式实测同一端点 → body 顶层键 `["data","request_id"]`，数据在 `data.items`（8 条）；
  3. 用真实 `apiList()` 读 Mock handler 响应 → `items.length = 0, total = 0`（jsdom 复现，断言 `<失败>` 稳定复现）。
- **影响**：`.env` 默认 `VITE_USE_MOCK=true`（`LoginView` 亦展示"Mock 演示模式"），因此**默认演示路径下**总览、运行时分发、节点、Provider、Secret、Channel、MCP、Profile 文档、测试、操作、指标日志、用户、审计等**全部列表安静地显示"暂无数据"**（非报错，更难察觉）；详情类页面（`apiGet` 走 `unwrap(data)`）正常。真实后端路径不受影响。
- **溯源与自我批评**：该缺陷自 `e8b4e58`（第 1 轮 B-01"平铺信封"修复）引入，**第 1 轮与第 2 轮两轮审查、以及两轮修复均未发现**——原因是历次 Mock 核对都停在 handler 代码/单端点响应形状，从未用真实 `apiList` 跑通"Mock → 列表"闭环，也没有任何测试覆盖该组合。
- **修复建议（改动很小）**：
  ```ts
  // mocks/helpers.ts —— 列表端点用平铺信封（与后端 page() 一致），单资源继续用 ok()
  export function okPage<T>(page: Page<T>, requestId = uuid()): Response {
    return HttpResponse.json({ ...page, request_id: requestId })
  }
  ```
  将 13 处 `return ok(page, requestId)` 改为 `okPage(page, requestId)`；并补一条回归测试：**注册真实 `src/mocks/handlers`，用 `apiList('/runtimes')` 断言 `items.length > 0`**（现有 180 用例均无此组合，故全绿也掩盖了该缺陷）。
- **分级理由**：不影响真实后端（生产/运维路径 18 页零错误已实测）；但使"一键切换 Mock"这一交付特性与全部 Mock 演示失效，属"影响质量、应修复"的 MAJOR。**若 lead 将 Mock 演示纳入本轮验收口径，应视为放行阻断项。**

### 🟢 MINOR（3）

| 编号 | 问题 | 位置 | 建议 |
|---|---|---|---|
| R3-m1 | 参数护栏静态扫描覆盖面有限：只扫 `api/modules` + `views`，正则仅识别字面量 `page_size: <数字>`；`page_size: bigPage.value`（`ref(250)`）逃逸（变异测试实证 14/14 仍全绿） | `tests/contractParams.test.ts:70-85` | 正则扩展为"任何 `page_size` 赋值 + 变量声明追踪"，或改为**运行期断言**（拦截器断言 `params.page_size ≤ MAX_PAGE_SIZE`）。当前 `apiList` 已有 clamp 兜底，故非风险路径 |
| R3-m2 | 死 API 方法仍存在且 Mock 无 handler（视图零调用）：`runtimesApi.state` / `upgradeReadiness`、`runtimeGroupsApi.get` / `publish`、`operationsApi.reconcile` | `api/modules/runtimes.ts:34-35,48,57-58`、`operations.ts:22-23` | 删除或标注 `[UNUSED]`；若保留，Mock 应显式加 handler，避免"定义了却演示时 404" |
| R3-m3 | `profilesApi.artifacts()` 返回的合成 `Page` 的 `page_size = items.length`（可能 0 或 >100），与契约 `page_size` 语义不符 | `api/modules/profiles.ts:32-35` | 固定为 `MAX_PAGE_SIZE`（100），或改为直接返回 `items: T[]` 避免误用；当前无调用方读取该字段，风险低 |

> 说明：**未发现**新的真实后端路径缺陷（BLOCKER 级）。本轮实机 42 项 + UI 18 路由 0 错误，可认为"前端 × 真实后端"契约面对齐已达标。

---

## 7. 亮点

1. **B-12 修得比要求更彻底**：不只改 16 个调用点，而是"常量 + `apiList` 运行期截断 + `apiListAll` 全量分页 + Mock `paginate` 镜像 400（含 page 校验、非整数校验）"四层防御，且 18 个契约列表端点实机全绿。
2. **护栏真的会失败**：`contractParams.test.ts` 经 5 组变异测试全部被拦（改动前确实拦不住 B-11/B-12），是"能证伪"的测试而非装饰。
3. **降级/幂等/CSRF 等既有纪律保持**：本轮 18 条路由实机巡检零 4xx，说明前几轮的 `apiList` 信封、CSRF 双提交、幂等键、权限档在真实后端下均稳定。
4. **修复报告诚实度高**：4 处历史不实表述逐条 inline 更正（保留原文 + 更正标记 + 索引），并主动写明"核查口径不严"，未美化。
5. **Mock 与后端的校验语义对齐到状态码粒度**：`RequestValidationError → 400`（非默认 422）这种细节被专门实机核实并镜像，说明开发方在"Mock 不假装"上已形成习惯。

---

## 8. 总体结论

### 8.1 判断

- 第 2 轮的 **2 BLOCKER + 3 MAJOR + 6 MINOR 共 11 项，全部实机闭环**（证据见 §3、§4）；
- 第 2 轮 BLOCKER 的两个失败场景——**Artifact 发布链路**（草稿→发布→状态，UI 全链路）与**分页上限**（18 端点 100/101 边界 + 18 页 UI 零 400）——在真实后端上 100% 通过；
- 三门禁独立复跑全绿（build / vitest 180 / lint / typecheck），生产包无 MSW，构建无循环导入告警；
- 新发现 **1 MAJOR（R3-M1，Mock 演示模式列表全空）+ 3 MINOR**，**均不触及真实后端生产路径**。

**结论：approved = true（通过）。**

### 8.2 放行附带条件（不阻塞，但需跟踪）

| 优先级 | 项 | 说明 |
|---|---|---|
| P1（演示前必做） | **R3-M1** Mock 列表信封 | 13 处 `ok(page)` → 平铺信封；补"真实 mock handlers + `apiList` → items>0"回归测试。改动 < 30 行，风险低 |
| P2 | R3-m1 护栏盲区 | 静态扫描扩面或改运行期断言 |
| P3 | R3-m2 / R3-m3 死方法/合成 Page 字段 | 清理或标注 |

> **路由建议（由 lead 决定）**：若本轮验收口径包含"Mock 演示模式可用"，则 R3-M1 应升级为放行阻断项（再做一轮最小修复复审，约 1 个 commit）；若仅以真实后端交付为准，可放行并开 R3-M1 的后续修复单。

### 8.3 建议（不阻塞）

1. 把本轮 `scratch/r3/probe_r3.py` + `scratch/r3/mut1/tests/mock_probe_r3.test.ts` 沉淀为仓库内长期回归资产（前者→`docs/evidence` 脚本集，后者→`tests/mockMirror.test.ts`），特别是"**用真实 `apiList` 打通 Mock handler**"这一类测试，正是本项目两轮漏检的根因。
2. 值域护栏统一改为"拦截器层断言"（不依赖源码静态扫描），可一次性覆盖 `page_size` / `limit`（logs le=200、audit export le=20000）/ `timeout_seconds`（le=300）/ `runtime_ids`（1..200）等全部带边界参数——本轮已核对这几项当前取值均合法。
3. UI 巡检脚本（18 路由 + 响应码采集）可纳入 CI，成本极低、收益直接（本轮 0 错误即由它兜底）。

---

## 附录：本轮证据清单

| 类别 | 路径 |
|---|---|
| 三门禁 / 类型检查原文 | `docs/evidence/frontend_r3/`（build.txt、vitest.txt、lint.txt、typecheck.txt） |
| 真实后端实机探针 | `docs/evidence/frontend_r3/probe_r3.log`、`probe_results.json`（42/42 PASS） |
| Mock 镜像比对 | `docs/evidence/frontend_r3/mock_cov.txt`、`fe_vs_mock.txt` |
| 护栏变异测试 | `docs/evidence/frontend_r3/mutation_results.txt` |
| 证据索引与操作说明 | `docs/evidence/frontend_r3/README.md`（含 UI 巡检与 R3-M1 复现） |
| 探针/复现脚本（未跟踪，不入库） | `frontend/flash-agent-frontend/scratch/r3/`（probe_r3.py、serve_preview.py、mutation_test.py、mock_cov.py、fe_vs_mock.py、mut1/tests/mock_probe_r3.test.ts） |

*审查人：frontend_reviewer（前端代码审查工程师）· 本轮**只审查、未修改任何业务代码**；未创建任务；未 push。所有探针实例已停止，临时库未触碰项目正式库。*
