# FIX-BUG001 工程日志 —— 配置发布页内刷新重载 Runtime 引用（生效徽标滞后）

- **任务**：t_0c3f41ae `[v1.1.2][FIX-BUG001]`
- **基线**：frontend main `32950e6`（未 push、main 未动、未改后端）
- **分支**：`v1.1.2/fix-bug001`
- **缺陷来源**：`docs/test_report_v112_verify.md` BUG-001（P2，用例 B-06 FAIL）

## 缺陷与根因

ConfigPublishView 工具栏「刷新」按钮原为 `@click="list.reload()"`：只重载版本列表，
不重载 `loadRefs()` 拉取的 runtimes 引用。“生效中”徽标数据源 `appliedRuntimeByVersion`
由 `runtimes[].applied_version_id` 计算，挂载时一次性加载——灰度/回滚改变 applied 版本后，
页内刷新徽标滞后（须 F5）。状态列因走 `list.reload()` 本就更新，与报告现象逐字吻合。

## 修复（最小 diff：src/views/ConfigPublishView.vue，+8/-1）

1. 新增 `refreshAll()`：`await Promise.all([loadRefs(), list.reload()])` —— 版本列表与
   Runtime 引用（含模板/分组）两路并行重载；`loadRefs` 逐域 catch、`useAsyncData.reload`
   自带序号/AbortController 防过期覆盖，错误语义与既有行为一致。
2. 「刷新」按钮改绑 `refreshAll`，并加 `data-test="refresh-all"` 钩子。

连带收敛（同一数据源）：作用域文案、回滚 Runtime 候选、灰度成员列表、模板作用域文案。
RuntimeDetailView 徽标按路由挂载实时拉取，刷新后 SPA 导航即正确（用例 3 覆盖，无需 F5）。

## 证伪用例（tests/configPublishRefreshRefs.test.ts，3 用例）

范式 ≡ configVersionDeleteUi.test.ts（真实 SFC × Element Plus 挂载 + API spy 替身）。
可变种子 + `mockImplementation` 动态读最新值，模拟服务端「灰度 v27 成功 → 回滚到 v25」；
「刷新」按钮按文案定位（基线无 data-test 钩子，证伪用例须能在基线运行）。

| 用例 | 断言要点 | 基线 32950e6 | 修复后 |
|---|---|---|---|
| 核心证伪 | listAll 再调用（≥2）；徽标 v26→v25 迁移；v27=已回滚/v25=已应用；tooltip Runtime 名 | **RED**（徽标停 v26） | GREEN |
| 双向护栏 | 刷新仍重载版本列表（防「只 reload refs」变异）；连续刷新幂等 | **RED** | GREEN |
| 旅程补全 | 刷新后 SPA 导航 Runtime 详情：概览徽标 + 生效面板 v25 行高亮（非 F5） | **RED**（发布页徽标未迁移） | GREEN |

- 基线红信号：`baseline_red.txt` —— 3/3 失败，失败原因均为「刷新后徽标应迁移到 v25」
  （行为红，非环境墙；无登录/缺 handler 类连带失败）。
- 修复后定向绿：`fix_green_targeted.txt` —— 本卡 3 用例 + 相邻 5 套件共 56/56 通过。

## 变异见证（注入→定向跑红→sha256 逐字节复原）

| 变异 | 注入 | 定向用例 | 结果 |
|---|---|---|---|
| M1_only_refs | `Promise.all([loadRefs(), list.reload()])` → `loadRefs()` | 双向护栏 | RED（版本列表重载断言） |
| M2_only_list | 同上 → `list.reload()`（等价基线缺陷） | 核心证伪 | RED（徽标迁移断言） |

两次变异后均按 sha256 逐字节复原（`fix_sha256.txt`：
`89e7e70f36cd4e167d1029b324516cb59cef146b96d99a1c47fdeca796c3885a`），
日志见 `mutation_M1_only_refs_red.txt` / `mutation_M2_only_list_red.txt`。

## 四门禁（修复树实测，全部 rc=0）

| 门禁 | 结果 | 日志 |
|---|---|---|
| vitest 全量 | **846/846（50 files）** | gate_vitest.txt |
| vue-tsc --noEmit | 0 错误 | gate_tsc.txt |
| vite build | 成功（14.47s） | gate_build.txt |
| eslint . | 0 error / 8 warning | gate_eslint.txt |

- 基数对基线实测：`--exclude` 本卡新文件全量跑 = **843/843（49 files）**
  （gate_vitest_baseline_count.txt），846 = 843 + 本卡 3 新用例；不引用旧卡过期总数。
- eslint 8 条 warning 全部位于 ProfileEditorView.vue / RuntimeDetailView.vue（本卡未触碰），
  与基线持平；本卡新增代码 0 新告警。
- 日志中 `ECONNREFUSED 127.0.0.1:3000` 为既有视图套件 jsdom XHR 噪音（全部用例仍通过），
  非本卡引入。
- 门禁运行树与修复 commit 代码文件逐字节一致（证据 commit 仅新增 docs/evidence，不影响门禁）。

## 提交

- 修复 + 证伪用例：见 git log（本目录父提交，feat/fix commit）。
- 证据 + 工程日志：本目录所在 commit（哈希见 git log，避免自引用）。
- 禁 push 遵守：未 push；main 未动；审查后由 lead 合入。
