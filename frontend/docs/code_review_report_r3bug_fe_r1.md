# 前端代码审查报告 — UI-01 哨兵值 + 构建版本戳（R3 BUG 批次 FE R1）

## 基本信息

| 项 | 内容 |
|---|---|
| 项目 | FlashAgent Console Web 前端（`/opt/data/projects/flash-agent/frontend/flash-agent-frontend`） |
| 审查范围 | HEAD `24f802c`，含本批 4 个 commit：`4455be1` fix(UI-01) / `e35aa91` feat(O-3) 版本戳 / `ba2f4e9` test(UI-01) 9 用例 / `24f802c` docs 三门禁证据 |
| 审查日期 | 2026-11-22（UTC） |
| 审查方式 | 只读审查 + 独立亲跑三门禁 + 真实浏览器实测 + 定点变异测试（red→还原 green） |
| 审查结果 | ✅ **通过（approved = true）** |
| 审查方 | frontend_reviewer（新会话接力卡 t_51bbaeab；前序同会话 4 次崩溃均为平台持久化故障，审查未产出，本轮从头执行） |

## 审查汇总

| 级别 | 数量 | 说明 |
|---|---|---|
| 🔴 BLOCKER | 0 | 无 |
| 🟡 MAJOR | 0 | 无 |
| 🟢 MINOR | 3 | 均不阻塞发布，建议后续批次处理 |
| ℹ️ INFO | 4 | 流程/环境说明与可选优化 |

## 1. 核销表（完成定义逐项）

| # | 审查点（任务书） | 结论 | 我方独立证据 |
|---|---|---|---|
| 1 | 三门禁一次全绿（输出重定向文件只读 tail） | ✅ 通过 | `build EXIT=0`（`✓ built in 12.81s`）；`vitest EXIT=0`（`Test Files 16 passed / Tests 316 passed`）；`lint EXIT=0`（eslint 零输出，日志 71B 仅 npm 提示行）。三条一次连续执行，日志落 scratch 目录 |
| 2 | `dist/build-meta.json` 含 commit+时间且与 HEAD 一致 | ✅ 通过 | `commit=24f802cda4b2a7da3c8ca97cae335676784cb8c1`＝`git rev-parse HEAD`；`commit_short=24f802cda4b2`；`branch=main`；`dirty=false`（与审查时 `git status --porcelain` 0 行一致）；`built_at=2026-11-22T08:45:49.082Z`（本次亲建构建时间） |
| 3 | 浏览器实测：「全部状态」选中如实显示、不回退占位符 | ✅ 通过 | 真实 Chrome + dev（Element Plus 真实下拉）：选中后 `[data-test=status-filter]` 文本 `"全部状态"`，`input.placeholder=""`、`aria-expanded=false`，无「请选择」回退 |
| 4 | 浏览器实测：五态过滤正确 | ✅ 通过 | 逐态点选 6 次（含往返），见 §3.2 表：显示标签/下发参数/条数/行状态四者全部自洽；「全部状态」wire 无 `status` 参数 |
| 5 | 审批主流程冒烟（列表/批准/拒绝） | ✅ 通过 | 列表默认 `status=pending` 2 条；批准 `apr-wecom-001` → toast `审批通过，任务已执行（只执行一次）`、行状态→**已执行**；拒绝 `apr-wecom-002` → toast `已拒绝该写任务，未执行业务写`、行状态→**已拒绝** |
| 6 | 502 `APPROVAL_EXECUTION_FAILED` 展示如实（不得误显示成功） | ✅ 通过 | 注入真实 502 错误信封后点击「重试批准」：渲染 `el-message--error` `[APPROVAL_EXECUTION_FAILED] 审批已通过但本次执行失败：…可再次批准重试`；**无 success toast**、行状态保持**执行失败**（未出现伪造的已执行） |
| 7 | 生产无 MSW | ✅ 通过 | `dist/` 仅 `assets/ index.html build-meta.json`，无 `mockServiceWorker.js`；`grep -ro mockServiceWorker dist/assets/*.js` 计数 0；`useMock()` 在 `import.meta.env.PROD` 硬 false |
| 8 | 14 用例（5 版本戳 + 9 视图级） | ✅ 通过 | `tests/buildMeta.test.ts` 5 例（真实仓库逐字一致/降级 unknown/落盘回读/落盘真实采集）；`tests/channelApprovalsFilter.test.ts` 9 例（1 默认 + 1 全部 + 5 `it.each` 五态 + 1 往返 + 1 空态三分支） |
| 9 | 新发现问题分级 | ✅ 完成 | 3 MINOR + 4 INFO，见 §4 |
| 10 | 开发侧工程日志 | ⚠️ 缺失（流程） | 本批仅 `docs/evidence/frontend_r3bug_ui01/` 三份门禁文本入库（开发收尾 run 崩溃后由 lead 检查点入库），无开发侧工程日志，见 INFO-01 |

## 2. 三门禁亲跑证据（本审查方独立执行）

```text
$ npm run build   # vue-tsc --noEmit && vite build
BUILD EXIT=0
  ...dist/assets/element-plus-BkT02ruZ.js 1,074.24 kB │ gzip: 338.64 kB
  (!) Some chunks are larger than 500 kB after minification.   ← 已知留档项（chunkSizeWarningLimit 已恢复默认 500，不掩盖）
  ✓ built in 12.81s

$ npm test        # vitest run
VITEST EXIT=0
  Test Files  16 passed (16)
       Tests  316 passed (316)
    Duration  6.09s (transform 6.26s, setup 0ms, import 11.20s, tests 9.24s, environment 14.29s)

$ npm run lint    # eslint .
LINT EXIT=0   （eslint 标准输出为空；日志仅 npm 提示行，共 71 字节）
```

与开发侧入库证据 `docs/evidence/frontend_r3bug_ui01/` 对齐：build 13.25s / vitest 316 全过 / lint 空——**数值级一致**，未见证据与实机不符。

## 3. UI-01 与审批流实测

### 3.1 「全部状态」回退缺陷已修复（核心回归）

```text
选中前：select 文本「待审批（pending）」  wire: ?page=1&page_size=20&status=pending
选中后：select 文本「全部状态」          wire: ?page=1&page_size=20            ← 无 status 参数
        input.placeholder=""（无「请选择」）  aria-expanded=false
```

代码侧对应 `src/views/ChannelApprovalsView.vue:40`（`ref<ApprovalStatus | 'all'>('pending')`）、`:95`（`statusFilter.value !== 'all'` 才下发）、`:267`（`value="all"`）。类型上 `'all'` 被排除在 `ApprovalStatus` 之外但保留在联合类型内，模板与 wire 映射一致；`el-select` 未设 `clearable`，故不存在清空回落 `''` 的新路径。

### 3.2 六态逐态实测（真实浏览器，含往返）

| 选中项 | 下拉回显 | 下发 query | 条数 | 行状态序列 | 空态文案 |
|---|---|---|---|---|---|
| 待审批（pending） | 待审批（pending） | `status=pending` | 2 | 待审批, 待审批 | — |
| 已批准（approved） | 已批准（approved） | `status=approved` | 0 | — | 该状态下暂无审批记录 |
| 已拒绝（rejected） | 已拒绝（rejected） | `status=rejected` | 1 | 已拒绝 | — |
| 已执行（executed） | 已执行（executed） | `status=executed` | 1 | 已执行 | — |
| 执行失败（failed） | 执行失败（failed） | `status=failed` | 1 | 执行失败 | — |
| 全部状态 | **全部状态** | `?page=1&page_size=20`（无 status） | 5 | 执行失败, 已拒绝, 已执行, 待审批, 待审批 | —（`all` 空态分支由用例覆盖） |

五态过滤行为与修复前一致，排序（最新在前）不变；`全部状态` 空态文案 `暂无审批记录` 由用例三分支断言覆盖（浏览器内该通道非空，未制造空数据）。

### 3.3 审批主流程冒烟

```text
列表默认 pending：共 2 条（apr-wecom-002, apr-wecom-001，最新在前）
批准 apr-wecom-001 → 确认框「确认批准该写任务？ 用户 zhang.san · 会话 finance-group-01 内容：…」
                   → toast[success]「审批通过，任务已执行（只执行一次）」→ 行状态 已执行
拒绝 apr-wecom-002 → toast[success]「已拒绝该写任务，未执行业务写」→ 行状态 已拒绝
```

### 3.4 502 `APPROVAL_EXECUTION_FAILED` 展示（不得误显示成功）

契约与后端 R1 报告确认：`POST /api/v1/channels/{id}/approve` 执行失败 → **502** `APPROVAL_EXECUTION_FAILED`，审批项派生 `failed`、可再次批准。

**注入方法与诚实边界**：dev 为 mock 模式，mock runner 恒成功（`src/mocks/handlers/resources.ts` 注释已明示活体失败路径由真实后端探针覆盖），故无法从 mock 产生 502。本审查在浏览器内对 `XMLHttpRequest.send` 加桩，仅对 `/approve` 返回契约同形 502 信封（`{error:{code:'APPROVAL_EXECUTION_FAILED',message:'…可再次批准重试'},request_id:'req-inj-502'}`），其余请求原样透传——**验证的是生产同源的响应解析与展示链路（axios→ApiError→视图 catch→toast），不是真实后端 502 产生链路**（后者由后端卡 t_965170f9 的 20/20 探针覆盖）。桩为浏览器运行时注入，未改动仓库文件。

```text
点击 failed 行「重试批准」→
  el-message--error：「[APPROVAL_EXECUTION_FAILED] 审批已通过但本次执行失败：Runtime 执行返回失败
                      （Provider 500），审批项已置 failed，可再次批准重试」
  无 success toast；行状态仍为「执行失败」；未伪造「已执行」
```

结论：502 展示**如实**，错误码与后端文案原样呈现，未降级为静默、未误显示成功。

### 3.5 定点变异（护栏用例真的会红）

`tests/channelApprovalsFilter.test.ts` 是否真能拦住原缺陷？在真实树上注入原缺陷后立即按备份还原（非副本）：

```text
变异：src/views/ChannelApprovalsView.vue:267  value="all" → value=""
  npx vitest run tests/channelApprovalsFilter.test.ts
  MUT_EXIT=1   Tests 2 failed | 7 passed (9)
    × 选中「全部状态」：输入框如实显示标签（不回退「请选择」），wire 不下发 status，列表为全量
    × 全部状态 ↔ 单状态往返切换：query 映射始终正确（先 all 后 executed 再 all）
还原：cp 备份 → sha256sum -c = OK（91529295ca52ac924cc6ab6945e84dba5a451986240b4fee8c8bee3af1a3a483）
      git status --porcelain = 0 行
复跑：Tests 9 passed (9)
```

护栏有效（红→还原→绿），用例不是空转。

## 4. 详细问题列表

### 🔴 BLOCKER 问题

无。

### 🟡 MAJOR 问题

无。

### 🟢 MINOR 问题

#### MINOR-01 `ChannelApprovalsView.vue` 502/其他错误分支不刷新列表，状态可能陈旧

- 位置：`src/views/ChannelApprovalsView.vue:146-165`（`catch` 内 409 / 404 分支均 `await load()`，`else` 分支只 toast）
- 描述：审批执行失败返回 502 时后端已把该项派生状态置 `failed`（契约明示「审批项已置 failed，可再次批准重试」），但前端 502 分支不重新拉取列表。若失败项此前是 `pending`，页面会继续显示「待审批」，与后端真实状态不一致，直到用户手动刷新或切换筛选。本次实测因点的是本就 `failed` 的行，视觉上无漂移，故未升级为 MAJOR。
- 影响：状态如实性（WC-006 的核心主张）在「pending → 执行失败」路径上存在窗口期；误判「还没审批」可能导致重复点击（服务端 claim + `already_executed` 保证只执行一次，故无数据风险，仅体验/如实性问题）。
- 修复建议：`else` 分支（含 502）同样 `await load()`，或至少对 `status === 502` 显式刷新，使列表立即反映 `failed`。

#### MINOR-02 构建工具链代码不在类型门禁覆盖内

- 位置：`tsconfig.json:24`（`include: ["src/**/*.ts", "src/**/*.d.ts", "src/**/*.vue", "tests/**/*.ts"]`）
- 描述：本批新增的 `scripts/build-meta.ts`（59 行，已进入构建主链路）与 `vite.config.ts` 均不在 `vue-tsc --noEmit` 的 include 范围；vitest 走 esbuild 转译、不做类型检查。即 `npm run build` 全绿并不代表这两个文件类型正确。
- 影响：构建脚本的类型漂移（如 `BuildMeta` 字段改名、`execFileSync` 选项写错）不会被三门禁暴露，只能在构建期运行时失败；对「版本戳」这类只在 CI 构建期执行的代码，暴露面被推后到发布环节。
- 修复建议：`include` 补 `"scripts/**/*.ts"`、`"vite.config.ts"`（或新增 `tsconfig.node.json` 并在 `typecheck`/`build` 脚本中串联），使工具链与 `src` 同门禁。

#### MINOR-03 502 失败仅 toast 提示，无持久错误区与「可重试」引导

- 位置：`src/views/ChannelApprovalsView.vue:159-162`（`ElMessage.error`，3s 自动消失）
- 描述：`listError` 持久 alert 通道只服务「列表加载失败」，决策失败（502/403）只走 toast。后端 502 message 含 Runtime `user_message`（可能较长，toast 截断），且是需要运维处置的信号。
- 影响：用户错过提示后页面无残留痕迹可直接定位失败原因（审计侧有 `channel.approve outcome=failure` 但不面向该操作者）。
- 修复建议：502 同时写入持久 alert（可复用 `listError` 或新增 `decisionError`），文案附「该项已置执行失败，可再次批准重试」，并在失败行上加内联标记。

### ℹ️ INFO

- **INFO-01 开发侧工程日志缺失（流程）**：本批 4 个 commit 仅入库 `docs/evidence/frontend_r3bug_ui01/{build,vitest,lint}_gate.txt`，无开发侧工程日志（开发收尾 run 崩溃，证据由 lead 检查点入库）。门禁数值与本次亲跑一致，故不影响结论；建议后续批次补 log 以保留决策与排障脉络。
- **INFO-02 mock 模式刷新需重新登录**：实测整页跳转后路由落到 `/login`（`/auth/me` 在 mock 会话下未恢复）。真实后端有 `auth.fetchMe()` 会话恢复路径（`src/stores/auth.ts:52`）+ CSRF Cookie 持久化，本次未对真实后端验证该路径，按环境/演示侧现象记录，不计入缺陷。审查期间为避免污染，dev 以自设临时 `VITE_DEMO_PASSWORD` 启动（仅本地演示口令，非真实凭据，未写入仓库）。
- **INFO-03 `commit_short` 12 位「与部署镜像 tag 口径一致」**：仅注释声明，仓库内无镜像 tag 生成处可佐证（`scripts/build-meta.ts:16`）。不影响版本戳可用性。
- **INFO-04 `build-meta.json` 仅含 commit/分支/dirty/时间**：不含前端 `package.json` version 与依赖锁版本，依赖溯源需另查；如需「产物 → 依赖集合」反查可后续补 `version` 字段（零成本）。

## 5. 亮点

- **UI-01 修复最小且对症**：根因是 `el-select` 对 `''` 显示 placeholder，改为非空哨兵 `'all'` 并只在非 all 时下发 `status`，未触碰过滤/排序逻辑；联合类型 `ApprovalStatus | 'all'` 让「哨兵不进 wire」在类型层就有约束，且组件未设 `clearable`，没有把 `''` 路径重新引入。
- **用例是真交互不是空转**：`tests/channelApprovalsFilter.test.ts` 挂载真实 SFC × Element Plus zhCn × 真实下拉 `mousedown`→点选，断言 `not.toContain('请选择')`（直接对准原缺陷），并额外断言 `hasOwnProperty('status') === false` 防 `'all'` 泄漏到 wire；我方定点变异实证其会红（2 failed），不是形式化护栏。
- **版本戳零依赖、可降级**：仅 `node:child_process/fs/path`，git 不可用降级 `unknown` 且不阻断构建；`built_at` 可注入使时间断言确定化；落盘→回读有独立用例。
- **生产无 MSW 双保险**：`strip-mock-service-worker` 插件（`apply:'build'`）剔除 worker 残留 + `useMock()` PROD 硬 false + main.ts 动态 import 门控；本次亲验 `dist/` 无 worker、bundle 内 0 处引用。
- **错误分级处理有谱**：409（状态被他处推进）→ warning + 刷新；404 → error + 刷新；503 → error + 持久 alert + 重试按钮；502 → error 如实展示。方向正确（MINOR-01/03 是在这条链上补最后一段）。

## 6. 建议的后续验证（不阻塞本次通过）

1. 真实后端复跑 502 全链路（前端 + 真实 Runtime runner 失败），验证「pending 项执行失败后列表是否自动显示 failed」——与 MINOR-01 的修复一并验收。
2. `tsconfig` 扩容后跑一次 `npm run build`，确认工具链纳入门禁且无新增类型错误（MINOR-02）。
3. 长期：`dist/build-meta.json` 增加 `version`，部署侧补充「镜像 tag ↔ commit_short」映射核对脚本（INFO-03/04）。

## 7. 结论

本批（UI-01 哨兵值 + 构建版本戳 + 14 用例）**通过审查**：0 BLOCKER / 0 MAJOR / 3 MINOR / 4 INFO。三门禁亲跑一次全绿、`dist/build-meta.json` 与 HEAD 逐字一致、生产包无 MSW、「全部状态」回显与五态过滤经真实浏览器逐态实测正确、审批列表/批准/拒绝冒烟通过、502 `APPROVAL_EXECUTION_FAILED` 如实展示为错误且未伪造成功。3 个 MINOR 均属状态时效性与工具链门禁覆盖，建议在后续批次处理，不阻塞发布。
