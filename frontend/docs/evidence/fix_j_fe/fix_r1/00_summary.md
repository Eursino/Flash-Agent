# FIX-J-FE-fix（t_7eaf73d5）修复证据 — R1 MAJOR-1 + 6 MINOR

分支 `v1.1/fix-j-fe`，基线 `f441be6`。修复报告：`docs/code_review_report_v11_fix_j_fe_r1.md`（0 BLOCKER / 1 MAJOR / 6 MINOR / 6 INFO）。

## 1. 源码修复（3 文件）

| 条目 | 文件 | 修复 |
|---|---|---|
| MAJOR-1 | `src/views/RuntimeDetailView.vue` | `applicableVersions` 增 `runtime_group` 分支：`groupIds = runtime.group_ids`，`t.scope_type==='runtime_group' && groupIds.includes(t.scope_id)`，镜像后端 `_template_applies` 与同分支 MSW；`watch(applicableVersions)` 在选中项失效/为空时回落首项（runtime 详情与版本列表并行加载，group_ids 后到场景）；空态/提示文案改「global / 所属分组 / 本 Runtime 作用域」（INFO-3 一并） |
| MINOR-1 | `src/views/ProfileEditorView.vue` | `loadMounts` 引入前台在途计数 `mountsForegroundPending`：前台分支 +1，finally -1，计数归零才清 `mountsLoading`（保留序列守卫丢弃过期响应语义，被丢弃请求也收敛 loading） |
| MINOR-2 | `src/views/SkillDetailView.vue` | `cvEmptyBodyFiles` computed + `cvValid` 追加「无空 body 附属文件」拦截；`cv-files-body-error` 显式列出空文件并指引「编辑补全或移除」；大小列区分「未返回」（剥离态）/「待补」（新建空文件）；`BODY_MISSING_HINT` 补脚本补全指引 |
| MINOR-3 | `src/views/RuntimeDetailView.vue` | `applyStrategy` ref + `el-radio-group data-test="apply-strategy"`（rolling/immediate），DryRun 与 Apply 共用透传（原两处硬编码 `'rolling'`） |
| MINOR-4 | `src/views/RuntimeDetailView.vue` | `watch(applyVersionId, () => { applyPreview.value = null })`（报告建议逐字实现） |
| MINOR-5 | `src/views/ProfileEditorView.vue` | `publishingArtifactId = a.id` 前移到 `ElMessageBox.confirm` 之前，catch（取消）复位（报告建议逐字实现） |
| MINOR-6 | `tests/fixJourneyFe.test.ts` | C1 改按基线也存在的按钮文本定位（红信号=行为而非元素缺失）；C2 增「在途重入确认框数量增量为 0」显式断言（原仅靠 20s 超时隐式兜底） |
| INFO-4 | 两视图 | 发布/DryRun/应用按钮单行化（eslint 三条 vue 格式规则均 off，安全） |

## 2. 用例（tests/fixJourneyFe.test.ts：18 → 22 例）

- **D1 期望更新**：`options.length` 3 → **5**（global×2 + 财务组 published×2 + rt-fin-01×1），删除把收窄钉成期望的 `not.toContain('财务组')`，保留客服组/研发组/draft/validated 排除断言。
- **新增 A7 [MINOR-2]**：含脚本技能剥离态 → 粘贴 SKILL.md 后空 body 脚本行仍拦截提交（`cv-submit` disabled + `cv-files-body-error` 列名）→ 经文件编辑器补全 → 创建 v2 回读脚本真实落库（不静默丢弃）。
- **新增 C3 [MINOR-5]**：确认前双击 → 确认框数恒 1（基线/f441be6 为 2）→ 取消收尾零请求、守卫复位（不消耗唯一草稿，C2 仍需发布）。
- **新增 D6 [MAJOR-1]**：财务组 v1 经面板可选 → DryRun（策略 immediate 透传 wire 断言）→ 切换版本旧预览清空 [MINOR-4] → Apply 202 受理 + desired 回填 cv-fin-v1 + 操作参数带策略。MSW 拦截器用 `request.clone()` 读 body（passthrough 真实 handler 仍需原始 body）。
- **新增 D7 [MAJOR-1]**：分组隔离 — rt-sup-01 下拉 = global×2 + 客服组×1 = 3，财务组/研发组/rt-fin-01 不得出现。
- **强化 B2 [MINOR-1]**：旧 GET 落地后 `mountsLoading===false` 且 `mountsError===null`。
- **强化 C2 [MINOR-6]**：首个确认框关闭后重入，显式断言 `.el-message-box` 数量 0。

## 3. 四门禁（修复分支，实跑）

| 门禁 | 结果 | 日志 |
|---|---|---|
| `npx vitest run` | **rc=0，38 文件 / 724 例全过**（720 基线 + 4 新增），22.12s | `05_vitest_full.txt` |
| `npx vue-tsc --noEmit` | **rc=0** | `06_vuetsc.txt` |
| `npx eslint .` | **rc=0** | `07_eslint.txt` |
| `npx vite build` | **rc=0**，built in 13.17s | `08_build.txt` |

目标文件单跑：`04_vitest_fixjourney.txt` → 22/22 passed（迭代过程 01–03 保留：A7 文件序、C2 关闭动画时序、D6 body clone、C3 用例顺序四处测试侧修正）。

## 4. 证伪（RED→GREEN，隔离 worktree 实跑）

同一份 22 例测试文件：

| 树 | 结果 | 日志 |
|---|---|---|
| 修复分支（本 commit） | **22/22 passed** | `04/05` |
| 卡基线 `f441be6` | **6 failed / 16 passed** — 6 红恰为本轮修复点，原 16 例不受影响 | `11_f441be6_red.txt` |
| 前端 main `5dcdce2` | **22/22 failed** | `10_baseline_red.txt` |

`f441be6` 六条红信号（全部为行为断言，非元素缺失/超时）：
- D1：`expected 3 to be 5`（MAJOR-1 组版本缺失）
- D6：`应有包含「财务组初始模板」的选项: expected undefined to be truthy`（MAJOR-1 组版本不可应用）
- D7：`expected 2 to be 3`（MAJOR-1 分组隔离）
- A7：`空 body 脚本行禁止提交: expected false to be true`（MINOR-2）
- B2：`前台 GET 被丢弃后加载态必须收敛: expected true to be false`（MINOR-1）
- C3：`确认前重入不得堆叠第二个确认框: expected 2 to be 1`（MINOR-5）

**坑位记录**：新建隔离 worktree 必须补 `.env` 符号链接（`DEMO_PASSWORD=import.meta.env.VITE_DEMO_PASSWORD`，gitignore 不入库）——否则 22 例全部挂在登录 `ApiError: 密码不能为空`，红信号是环境而非行为（`09_baseline_red.txt` 为鉴权墙反例，`10` 为补 .env 后的真实行为红）。另：主 mock db 跨用例持久（仅 resetSkillDb，无 resetDb），消耗性用例（C2 发布唯一草稿）必须排在非消耗性用例（C3 取消收尾）之后。

## 5. 纪律

只 add 本卡路径（3 视图 + 1 测试 + 本证据目录）；未 push；未改 main；未触碰后端；临时 worktree `.worktrees/fix-j-fe-fix-red` 已 `git worktree remove` 清理。