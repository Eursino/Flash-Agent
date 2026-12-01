# v1.3.4 FIX-FE-MINOR 证据包（t_33d987ed）

分支 `v1.3.4/fe-minor-fix`（基线 frontend main `da59483`，未 push、main 未动）。
范围仅 P3-1 / P3-2 / P3-4 显示语义（lead 窄指令：禁重做已提交修复、禁扩大）。

## 提交链

| commit | 内容 |
|---|---|
| `5bd2eb3` | 证伪基线：tests/v134FeMinorFix.test.ts 20 用例（19 红 / 1 绿，全为语义断言红） |
| `31b7d0d` | 修复：P3-1 权威风险级文案 + P3-2 Console 已决策卡片态标注 + P3-4 unresolved 拦截标注 + 契约同步 42d6b6df（15 文件 +235/−58） |
| 本证据包 commit | 门禁日志 + 契约对账 + 浏览器截图 9 张 + DOM 证据 + 工程日志 |

## 三项修复与证据对照

### P3-1 风险级文案（按后端权威 risk_level 映射，不低估风险）
- 实现：`src/utils/approvalInbox.ts` `channelRiskLevel()` + `RISK_LEVEL_LABELS/TAGS`，逐字镜像后端 `_approval_risk_level`：stored 非法/缺失按 pending_tool_calls 最高档回填，工具项缺风险级 → privileged fail-closed；无 pending 且 stored 无效 → `''`（未评级，不当 business_write）。
- 文案：privileged=高危（privileged）/danger；business_write=中危（business_write）/warning；read_only=低危（read_only）/info；''=未评级（无待执行调用）/info。
- 截图：`shots/p3_1_dialog_risk_privileged.png` —— 决策弹窗「风险级」红色标签「高危（privileged）」（种子 apr-wecom-001 额度调整类任务）。
- 证伪：基线断言「privileged 显示业务写」红 → 修复后绿（01/03 日志）。

### P3-2 Console 已决策卡片态标注（不臆造通道回帧）
- 实现：`src/utils/wecomConnection.ts` `consoleDecidedCardState()` / `cardStateDisplay()`；触发条件 decided_at 存在 && decided_via ∈ {console, null（历史兼容）} && card_state ∈ {pending, processing}。card_state=null 返回 null 不展示。
- 文案：标签「Console 已决策」（info）+ 说明行「Console 已决策（企微卡片态以通道回帧为准）」。
- 截图（before/after 对）：
  - `shots/p3_2_before_workbench_pending_card.png` —— 决策前：待审批（橙）+ 待点击（warning）。
  - `shots/p3_2_workbench_console_decided.png` —— Console 批准后工作台行：已执行（绿）+ Console 已决策（灰/info）。
  - `shots/p3_2_dialog_console_decided_line.png` —— 工作台只读详情弹窗：卡片状态「Console 已决策」+ 完整说明行 + 风险级「高危（privileged）」+ 执行时间。
  - `shots/p3_2_channel_page_card.png` —— 通道审批页 apr-wecom-001 行同口径。
  - `shots/p3_2_channel_dialog_line.png` —— 通道页只读详情弹窗同口径。
- 证伪：基线断言「Console 批准后卡片仍待点击」红 → 修复后绿。

### P3-4 unresolved_tool_intent 拦截标注（fail-closed 正确结果 ≠ 故障）
- 实现：`src/utils/stateMachine.ts` `testStatusDisplay()` 分流；TestCenterView 状态列/详情消费；结果列「已拦截」warning。
- 文案：「未解析工具意图（已拦截）」warning；详情横幅「结束原因：未解析工具意图（fail-closed 拦截）」；普通失败仍红色「失败」。
- 截图：
  - `shots/p3_4_testcenter_unresolved_warning.png` —— test-seed-07 状态列 warning「未解析工具意图（已拦截）」。
  - `shots/p3_4_detail_finish_label.png` —— 详情弹窗 warning 状态标签 + 结束原因横幅 + 停止原因 unresolved_tool_intent。
  - `shots/p3_4_control_normal_fail_red.png` —— 对照：真实失败 run（simulate=fail，test-mx4lpp1m3）仍红色「失败」+ 结果列红色「失败」。
- 证伪：基线断言「unresolved 显示红色失败」红 → 修复后绿。

## 门禁（最终提交树复跑，非复用旧日志）

| 门禁 | 结果 | 日志 |
|---|---|---|
| 证伪基线定向 @5bd2eb3（detached worktree） | **19 failed / 1 passed (20)** | 01_baseline_red.txt |
| 基线全量 @5bd2eb3 | 65 files / 1167 passed | 02_baseline_full.txt |
| 修复树定向 v134FeMinorFix | **20 passed (20)** | 03_after_targeted_green.txt |
| vitest 全量 | **66 files / 1187 passed (1187)**（基线 1167 + 新增 20） | 04_vitest_full.txt |
| vue-tsc --noEmit | 0 错 | 05_vuetsc.txt |
| eslint . | 0 errors / 8 warnings（存量：ProfileEditorView / RuntimeDetailView，非本卡文件） | 06_eslint.txt |
| vite build | ✓ built in 13.30s | 07_build.txt |

## 契约对账（08_contract_md5.txt）

md5 **42d6b6dfa492eb8512bd6fcdd460cb0d**，113 paths，四方严格相等：
1. FE 快照 tests/contract-snapshot/openapi.json
2. FE docs/contracts/openapi.json
3. monorepo 根 /opt/data/projects/flash-agent/docs/contracts/openapi.json
4. 后端真源 v1.3.4/be-minor-fix @ 33d0040:docs/contracts/openapi.json

（后端 main 的 394b7223… 为 v1.3.1 旧版，尚未合入 v1.3.4，不作为对账基准。）

## 浏览器取证方法

- dev server：本 worktree `npx vite --port 5299 --strictPort`（5199 为他卡 t_1f199678 占用，未动）；mock 模式（VITE_USE_MOCK=true）。
- 登录：真实表单 DOM 输入，口令页面侧 `import('/src/mocks/db.ts').DEMO_PASSWORD`（不落盘不回显）。
- 导航：SPA router.push（不整页重载，保 MSW SW 与小视口布局）；截图前 Page.bringToFront + 等可见 overlay 归零。
- 视口：1600×1000（CDP Emulation.setDeviceMetricsOverride）；目标行/弹窗字段 scrollIntoView 防截断。
- 全部 9 张截图经 vision 目检确认文案/颜色；DOM 断言文本见 browser_dom_evidence.txt。
- P3-4 红色对照：mock 种子 test-seed-05 会被 computeTest 时间线重算翻绿（存量 mock 行为，非本卡范围），故经页面侧 testsApi.create(simulate:'fail') 造真实失败 run 取证。
- 取证后 dev server 已 kill（仅本卡 5299）。