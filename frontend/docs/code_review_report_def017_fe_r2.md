# 前端代码审查报告 — DEF-017 M-1 MAJOR 修复 R2 快审

## 基本信息

| 项 | 内容 |
|---|---|
| 项目 | FlashAgent Console 前端（Vue 3 + TypeScript strict + Vite + Element Plus） |
| 审查范围 | 前端仓库 `d677fdd..063afef`（2 commit：`581e283` 修复+用例 / `063afef` 证据），主文件 `src/views/ConfigPublishView.vue` + `tests/configPublishEmptyScope.test.ts` |
| 被审缺陷 | R1 报告 §5 **M-1**：预筛作用域 0 模板时 `openCreate` 静默回退绑定全局 `company-default`，下拉空白但可提交 |
| 修复卡 | `t_0fe505fe` |
| 审查日期 | 2026-11-22（UTC） |
| 审查轮次 | R2（执行视角：独立跑通 + 真实浏览器 + 变异实验） |
| 审查结果 | **✅ 通过（approved = true）** |

## 审查汇总

- 🔴 BLOCKER：**0**
- 🟡 MAJOR：**0**
- 🟢 MINOR：**5**
- ⚪ INFO：**4**

R1 的 1 BLOCKER（新库首访 `config:effective` 500）+ 1 MAJOR（M-1 静默绑定全局）中，本卡只负责 M-1；**M-1 已确认修复**（真实浏览器 + 服务端 wire 双重证实）。BLOCKER 不属本卡范围，沿用 R1 结论。

## 核销表（逐项独立验证）

| # | 修复声明 | 验证方式 | 结论 |
|---|---|---|---|
| 1 | `openCreate` 仅取可见（预筛后）集合，绝不回退 `templates[0]` | 代码 `:282-300`；真实浏览器在「预筛 runtime 甲·0 模板」下点「新建配置版本」 | ✅ 未打开版本对话框、无 `POST /config-versions`，回退逻辑已删除 |
| 2 | 0 模板时明示警告 + 引导建模板（作用域预选） | 浏览器实点页头「新建配置版本」 | ✅ 逐字警告：`该作用域暂无模板，请先创建该作用域的模板，再新建配置版本（已为你打开模板创建，作用域已预选）`；仅打开「新建配置模板」，作用域 = `Runtime（runtime）` + `runtime-r2-甲-空作用域` |
| 3 | 空态卡明示 + 「先创建模板」按钮 | 浏览器 DOM + 实点（第二个入口） | ✅ 卡片 `配置模板（0）` 下渲染「该作用域暂无模板 —— …不会绑定其他作用域（如全局默认）的模板。」+「先创建模板」；点击 → 模板对话框作用域预选为 `runtime-r2-丙-空作用域` |
| 4 | 下拉同源（如实显示绑定）+ 作用域标注 | 浏览器读 `aria-controls` 指向的 options | ✅ 预筛甲作用域建模板后，版本对话框选中项 = `runtime-甲-闭环模板（Runtime）`（非空白），options 恰为 `['runtime-甲-闭环模板（Runtime）']`，`company-default` 不在可选集 |
| 5 | `submitCreate` fail-closed（预筛生效时禁提作用域外模板） | 代码 `:337-344` | ✅ 逻辑正确（`scopeFilter` + `templateById` 双条件）；**UI 正常路径不可达**（见 MINOR-4，仅防御） |
| 6 | 无绑定禁用创建 | 代码 `:832` `:disabled="!createForm.template_id"` | ✅ 绑定存在时按钮可用；空绑定分支 UI 不可达（见 MINOR-4） |
| 7 | 5 个新用例 E1–E5，vitest 424 | 亲跑 `npx vitest run`（21 文件） | ✅ **424 passed / 424**（exit 0）；单跑新文件 **5 passed** |
| 8 | 三门禁一次全绿 | 亲跑 lint / vue-tsc / vitest / build（输出重定向） | ✅ lint exit 0（零输出）；vue-tsc exit 0（零输出）；vitest 424/424；build exit 0（**13.23s**，`dist/build-meta.json` commit=`063afef` branch=main dirty=false） |
| 9 | 浏览器冒烟 5 检查点 PASS（wire 终裁绑定 runtime 新模板非全局） | 自建隔离环境独立复现（见下 §复现环境） | ✅ **独立复现 PASS**：草稿 `template_id = runtime-甲-闭环模板`（`scope_type=runtime`、`scope_id=甲`），全局模板下版本数仍为 1（种子 v1），未出现静默绑定 |
| 10 | 既有配置旅程不回归（有模板路径） | Runtime 详情「去配置」→ 建版本 → 校验 → 发布 | ✅ 预筛乙作用域（1 模板）：版本下拉如实 `runtime-乙模板（Runtime）`；建草稿 v2 → 校验「校验通过…validated」→ 发布「发布成功，影响 1 个 Runtime」 |

### 复现环境（隔离、用后即清）

- 后端：`backend/flash-agent-backend` `.venv` + 一次性 SQLite（`FA_DB_FS_GUARD_ENABLED=0`，随机 admin 口令/MASTER_KEY，migrate head 0006 + bootstrap 6 角色）
- 前端：**生产包** `dist`（`VITE_API_BASE_URL=` 空 + PROD 硬门控禁用 MSW），由静态站 `127.0.0.1:5188` 同源反代 `/api` → 隔离 uvicorn `127.0.0.1:18099`（`FA_ALLOWED_ORIGINS` 含 5188，规避 CORS/Origin 拒绝这一环境假象）
- 种子（真实 HTTP）：`runtime-r2-甲-空作用域`（0 模板）、`runtime-r2-乙-有模板`（runtime 模板 + 已发布 v1）、全局 `company-default` + 全局 draft v1；断言前置 `runtime 甲作用域模板 = 0`
- 登录：API 取得 `fa_session`/`fa_csrf` 后经 CDP 注入浏览器，未在页面输入口令
- 收尾：进程按 PID kill（18099/5188 端口关闭）；DB/凭据/变异副本全部删除；浏览器 Cookie 清空、标签关闭

### 服务端 wire 终裁（浏览器所建草稿）

```
new_tpl  id=d79a99ff… scope_type=runtime scope_id=07aaf257…（=runtime-r2-甲）
draft    template_id=d79a99ff… tpl_name=runtime-甲-闭环模板 tpl_scope_type=runtime tpl_scope_id=07aaf257…
global_tpl_versions=[(1, 'draft', '公司默认（全局）')]        ← 全局模板下未新增版本
WIRE VERIFY: PASS
```

## 详细问题列表

### 🔴 BLOCKER 问题

无。

### 🟡 MAJOR 问题

无。

### 🟢 MINOR 问题

#### 1. `src/views/ConfigPublishView.vue` 「清除预筛」静默把版本列表收窄到第一个模板
- 位置：第 117–120 行（`clearScopeFilter`）
- 描述：`clearScopeFilter()` 把 `templateFilter` 置为 `templates.value[0]?.id`。真实浏览器实测：乙作用域 3 条模板/3 条版本，点「清除预筛」后模板卡恢复 3 条，但**版本表只剩 `company-default` 的 v1**（另两条 runtime 作用域版本消失），工具栏筛选值变为 `company-default` 且无「系统已代设」提示。
- 影响：用户刚清除预筛就会「看不到刚才的版本」，容易误判数据丢失；此为既有逻辑，但 M-1 修复把「预筛→空态→引导」变成主用路径后，该副作用更易被触发。
- 修复建议：清除预筛时 `templateFilter.value = ''`（恢复全量），或保留收窄但在筛选器旁明示「已按 X 过滤（自动）」并给一键清空。

#### 2. `src/views/ConfigPublishView.vue` 预筛 0 模板时版本表不过滤，混显其他作用域版本
- 位置：第 661 行（`onMounted` 中预筛分支 `templateFilter = visibleTemplates[0]?.id ?? ''`）
- 描述：预筛甲作用域且 0 模板 → `templateFilter=''` → 版本表列出全局 v1 与乙作用域 v1/v2。虽然「作用域」列如实标注（不构成误导性错误），但与「已预筛该作用域」的横幅语义不一致。
- 影响：轻度认知负担；有被误读为「这些版本属于本 Runtime」的风险。
- 修复建议：预筛且无模板时，版本表显示明确空态（或加一行「当前作用域暂无版本」），而不是回落到全量列表。

#### 3. `src/views/ConfigPublishView.vue` 模板加载失败与「真无模板」不可区分
- 位置：第 86–100 行（`loadRefs` 内 `catch { templates.value = [] }`）+ 第 739–747 行新空态卡
- 描述：模板列表请求失败（网络/权限/后端异常）时 `templates` 被置空、`refsLoading=false`，页面渲染「暂无配置模板 —— 请先创建模板」并给出主按钮「先创建模板」。错误态被呈现为空态。
- 影响：用户在故障时被引导去建重复模板（后端同名+同作用域会 409，但体验与判断被误导）；无重试入口。
- 修复建议：`loadRefs` 区分 `refsError`，空态卡在 `refsError` 时渲染错误提示 + 「重试」按钮（`loadRefs` 可复用 `PageState`）。

#### 4. 三处防御性分支无测试覆盖，且正常 UI 路径不可达
- 位置：`createTemplateOptions`/`createTplLabel`（第 302–317 行）、`submitCreate` fail-closed（第 337–344 行）、`:disabled="!createForm.template_id"`（第 832 行）
- 描述：`grep` 结果证实 `tests/configPublishEmptyScope.test.ts` 未出现 `disabled` / `不属于当前预筛作用域` / `当前预筛作用域外` 断言。**变异实验**：把下拉 options 由 `createTemplateOptions` 改回 `visibleTemplates`（即撤销「同源」修复），5 个用例仍 **全绿**；而还原 `openCreate` 回退 `templates[0]` 的变异则使 **E2/E3/E5 失败**（说明主缺陷守卫有效、但上述三处无守卫）。
- 影响：当前无功能缺陷（代码逻辑经审读正确），但「同源/禁用/fail-closed」三项声明一旦被后续重构改坏，测试不会报警。
- 修复建议：补一条直接置空 `createForm.template_id` 的用例断言「创建草稿」按钮 `disabled`；补一条把绑定模板改为作用域外模板的用例断言 `submitCreate` 不发请求并提示；`createTemplateOptions` 分支可经「列表刷新后模板被移出预筛」构造。

#### 5. 「· 当前预筛作用域外」标注分支在 UI 上不可达
- 位置：第 305–317 行
- 描述：`createTemplateOptions` 追加作用域外绑定并加标注的路径要求「`createForm.template_id` 指向一个不在可见集合中的模板」，但 `openCreate` 必取可见集合、`createFromTpl` 的模板行本身就在可见集合内 → 正常运行不可达（仅并发删除/改作用域等竞态可触发）。
- 影响：无害的防御代码；读者容易误以为有额外可选集。
- 修复建议：注释标明「防御性，正常路径不可达」，或改为在检测到该状态时直接提示并重置绑定。

### ⚪ INFO

1. **加载态门控有效**：CDP 注入 700ms 延迟后轮询 DOM 未观察到「暂无模板」空态闪现，与 `refsLoading` 门控设计一致（轮询稀疏，属弱证据；代码路径明确）。
2. **变异实验（throwaway 副本，`node_modules` 软链，仓库零改动）**：M1 还原 `visibleTemplates[0]?.id ?? templates[0]?.id` → `3 failed | 2 passed`（E2/E3/E5）；M2 撤销下拉同源 → `5 passed`（见 MINOR-4）。
3. 证据 commit `063afef` 中 `gate_vitest.txt`（424 passed）、`gate_build.txt`（built in 11.86s）、`08_journey_checkpoints.json`（5/5 PASS）与本次独立复跑结果一致；证据目录真秘密扫描未见口令/密钥（命中项为资源 ID/字段名）。
4. 本次构建 `dist/build-meta.json` = `commit 063afef / branch main / dirty false`，构建产物与工作树一致（未出现「拿旧包冒烟」）。

## 亮点

- **多层 fail-closed**：入口层（`openCreate` 不回退）+ 选项层（同源 options）+ 提交层（作用域校验），三层叠加使「静默绑定全局」在结构上不可能复发。
- **加载态 vs 空态分离**：`refsLoading` 使「0 模板」引导不会在请求未完成时误报，属正确的问题定义（不是简单的「下拉默认值」补丁）。
- **测试是真回归测试**：真实 SFC 挂载 + Element Plus + API spy，断言的是「对话框是否出现 / payload.template_id 是否等价于新模板 / options 精确相等」，而非源码文本快照；变异实验证实其对主缺陷有杀伤力。
- **UI 文案不推责**：空态与对话框均明示「不会绑定其他作用域（如全局默认）的模板」，与后端作用域语义一致。

## 总结

M-1（预筛空模板静默绑定全局）确认修复：真实浏览器在隔离新库 + runtime 作用域 0 模板前置下，走完「空态引导 → 按预选作用域建模板 → 建版本 → 服务端 wire 核验」闭环，草稿绑定 `runtime` 作用域新模板，全局模板下未新增版本；三门禁亲跑一次全绿（lint/tsc 零输出、vitest 424/424、build exit 0 13.23s）；既有「去配置 → 建版本 → 校验 → 发布」旅程无回归。

遗留为 5 个 MINOR（均为体验/可测性，不含功能错误）与 4 个 INFO，不阻塞发布。R1 的 BLOCKER（新库首访 `config:effective` 500）不在本卡范围，需由对应修复卡闭环。

**审查结论：approved = true。**
