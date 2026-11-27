# [v1.2][W1-6-FINISH] F2 前端精准收尾 — 工程日志（t_f99a2ff6）

日期：2026-11-27 · 分支：`v1.2/w1-6-http-fe` · worktree：`.worktrees/t_59fa6533`
前卡 t_59fa6533 预算耗尽（150/150）blocked，本卡仅收尾，未重做已提交的表单/审计面板/MSW/schema/契约。

## 提交链（基线 42c8e72，未 push、main 未动、未改后端）

| commit | 内容 |
|---|---|
| 708544d | 前卡 WIP 落盘：tests/httpToolConfig.test.ts（审计平铺信封 apiGet→apiList、补 resourceHandlers 域、jsdom 环境、LoginView mock） |
| 65f854c | 门禁修复（5 文件，+18/-9）：3 处失败断言 + vue-tsc 4 错 + eslint 1 error |
| （证据提交） | 本日志 + 四门禁新鲜日志 + 后端实测探针输出（哈希见 git log） |

## 修复明细（全部为测试断言/类型/lint 收尾，零业务行为变更）

1. **tests/httpToolConfig.test.ts**：尾点主机名 `example.com.` 的断言原期望「归一后重复」，
   但后端权威 `_host_entry_error`（d13db76，backend HEAD 即 d13db76，config_schema.py 无后续改动）
   结构校验先于归一化：`suffix.endswith('.')` → `主机名不能以 . 开头/结尾，也不能出现连续点（HTTP_HOST_FORMAT_INVALID）`。
   前端镜像逐字正确，是测试断言写错。用后端 venv 实测取证（backend-host-semantics-probe.txt）后改断言，
   并补 denied 大小写重复用例保持「denied 与 allowed 同规则」覆盖。
2. **tests/configSchemaValidation.test.ts**：F2 新增引导键 `tools.http_request`（tools 与 channels 之间），
   期望键列表 8→9。
3. **tests/configPublishDef017.test.ts**：示例段插入按钮并集 6→7（+tools.http_request 示例段）。
4. **src/components/HttpToolEditor.vue**：
   - el-switch `@change` 签名 `(value: boolean)` → `(val: string | number | boolean)`（EP 事件类型），判定改 `val !== true`，语义不变（TS2322）；
   - 三处 v-for 未用项变量 `h`/`p` → `_h`/`_p`（TS6133）。
5. **src/utils/configSchema.ts**：isAscii 正则 `\x00` 触发 no-control-regex，按仓库既有惯例加
   `eslint-disable-next-line` 豁免注释（同 runtime-tags.ts/skills.ts/profileInline.ts 三处先例）。

## 四门禁（最终提交树 65f854c 复跑，新鲜证据）

| 门禁 | rc | 结果 | 日志 |
|---|---|---|---|
| vitest run | 0 | **818/818 passed，46 files**（前卡基线 815，+3 为本次断言修复后全绿） | vitest.txt |
| vue-tsc --noEmit | 0 | 0 errors | vue-tsc.txt |
| npm run build | 0 | ✓ built in 12.78s | build.txt |
| eslint . | 0 | **0 errors / 8 warnings**，与基线 ba336eb 持平 | eslint.txt |

eslint 8 warn 对账：同文件（ProfileEditorView.vue / RuntimeDetailView.vue）同规则
（vue/multiline-html-element-content-newline）同数量；RuntimeDetailView 行号 685/692→676/683
为 F2 已提交改动引起的平移，按钮内容逐字一致（DryRun 预览/应用配置），本卡未触碰该文件。

## 契约对齐 backend d13db76 核验

- 三副本 md5 一致：`27a6ba1882ef308273d9a80dd5de1626`
  （monorepo 根 docs/contracts/openapi.json = tests/contract-snapshot/openapi.json = backend docs/contracts/openapi.json）。
- 后端副本与 `git show d13db76:docs/contracts/openapi.json` md5 一致，backend HEAD=d13db76 且该文件工作区无改动。
- **109 paths / 146 ops**；src/api/generated/contract-routes.ts 146 条逐一对应；
  channelContract 漂移守卫 18/18 绿（含在全量 818 内）。

## 纪律核查

- 只 add 本卡路径（5 个修复文件 + 本证据目录）；未 push、main 未动、未改后端。
- 未重做已提交的配置表单/审计面板/MSW/schema/契约（42c8e72/a296cd3 原样保留）。
- 门禁证据对最终提交树复跑（修复后未复跑即归档是典型残留缺陷，已规避）。
