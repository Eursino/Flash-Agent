# [v1.1.1][FIX-FE2-FOLLOWUP] D5 复审遗留 4 MINOR 收口报告

- 任务：t_e3c11b57（来源 `docs/code_review_report_v111_fix_fe2_r1.md`，t_97f83baa 独立审查 approved=true，0 BLOCKER / 0 MAJOR / 4 MINOR）
- 分支：`v1.1.1/fix-fe2-followup`（worktree `.worktrees/t_e3c11b57`），基线 `v1.1.1/fix-fe2` @ **7a64cea**
- 修复 commit：**b1a4d8d**（5 文件，+529 −18）
- 日期：2026-11-27（UTC）
- 结论：**4 MINOR 全部收口；四道门禁全 0；既有 745 例零回退（760 = 745 + 15 新增）；未改后端、未 push。**

## 一、逐条收口

### MINOR-1 超限粘贴「计数器可见的静默截断」→ 显式 warning

- 根因：FIX-FE2 已把 maxlength 对齐后端并加计数器，但超限粘贴仍只有计数器变化、无显式提示。
- 修复：新增公共指令 `src/directives/pasteGuard.ts`（`v-paste-guard="上限"`）：
  挂 el-input 组件根节点、捕获阶段监听冒泡 paste，`clipboardData.getData('text').length > 上限`
  即 `ElMessage.warning('内容超出 N 字上限，已截断至 N 字，请确认尾部内容')`。
  只提示、不改动原生截断（上限已与后端一致，不产生夹缝文本）。
- 覆盖（卡片三处 + 复审同列位置，统一口径）：
  | 位置 | 字段 | 上限 |
  |---|---|---|
  | SkillDetailView 新建版本 | cv-changelog | 2000 |
  | SkillDetailView 元数据编辑 | description / display_name | 1000 / 128 |
  | SkillsView 创建 | description / display_name / slug | 1000 / 128 / 64 |
  | SkillsView 编辑 | description / display_name | 1000 / 128 |
- 证据：基线 5 条超限粘贴用例全红（无 warning）→ 修复全绿；负向用例（100 字 ≤ 2000 不提示）基线/修复均绿。
- 变异 M1：`if (text.length > limit)` → `if (false && …)` → **5 failed | 1 passed**（负向仍绿），还原。

### MINOR-2 「版本合计 2MB」守卫分支无用例 → 补测 + 删分支变异

- 说明：第三分支代码在基线已存在（FIX-FE2 引入），本条为**补测**；按任务书以「删掉该分支 → 用例必红」作为红证据。
- 用例（真实 UI 路径）：md 250KB + 经文件编辑对话框逐个添加 8×240KB 脚本（每个 <256KB）
  → 合计 2170KB > 2048KB，`cv-size-error` 含「版本总体积」且不含「单文件」、`cv-submit.disabled === true`。
- 证据：基线绿（分支存在）→ 修复绿；变异 M2：删除 `cvTotalBytes > SKILL_MAX_VERSION_BYTES` 分支
  → **1 failed**（用例必红），还原。守卫文案/口径逐字未变。

### MINOR-3 大正文实时预览卡顿（预存在）→ 按需 v-if + 300ms 防抖 + flush:post 汇总缓存

- 根因：`<MarkdownView :source="cvForm.skill_md" />` 无条件渲染，每次输入同步重渲染全文
  （复审实测 80,000 字单次输入 8,436ms）；`cvTotalBytes` computed 每键同步重算全部文件 UTF-8 字节。
- 修复（SkillDetailView.vue）：
  1. 预览默认关闭：`cvPreviewOn` + `el-switch`（data-test `cv-preview-toggle`），`MarkdownView v-if="cvPreviewOn"`，
     关闭态显示提示（`cv-preview-off-hint`）→ 默认零渲染开销；
  2. 开启瞬间立即同步当前正文（`onCvPreviewToggle`，避免首次空白）；开启期间输入走 **300ms 防抖**
     （`cvPreviewTimer`，弹窗关闭/组件卸载清理定时器）；
  3. `cvMdBytes` / `cvFileBytes` / `cvTotalBytes` 由 computed 改 ref + `watch(…, { flush:'post', immediate:true })`
     汇总缓存 → 每键不再同步重算；`cvSizeError` 三段文案与判定口径逐字不变。
- 证据：基线 4 条预览行为用例全红（无开关/无防抖/无卸载）→ 修复全绿；
  「flush:post 缓存口径不变」回归用例（md 1KB + 脚本 2KB → 「版本合计 3.0 KB」、无错误、可提交）基线/修复均绿。
- 变异 M3：取消防抖（watch 内直接赋值 source）→ 防抖用例红（**1 failed | 4 passed**），还原。

### MINOR-4 MSW 校验顺序与后端相反 → changelog schema 校验上移

- 根因：`src/mocks/handlers/skills.ts` POST versions 中 `entryErr`（SKILL_ENTRY_INVALID）先于
  changelog 长度校验；后端 pydantic 在路由处理前校验请求体，schema 错误应先于一切服务层错误。
- 修复：changelog schema 校验块（400 VALIDATION_ERROR / string_too_long / loc `body.changelog`）
  上移至 **archived（409）与 entryErr（400）之前**。上移范围扩到 archived 守卫之前，语义更贴后端。
- 证据：
  - 「SKILL.md 为空 + changelog 2001 字」双违规：基线抛 SKILL_ENTRY_INVALID（红）→ 修复抛 VALIDATION_ERROR（绿）；
  - 「archived + changelog 超长」：基线抛 SKILL_ARCHIVED（红）→ 修复抛 VALIDATION_ERROR（绿）；
  - 回归「仅 SKILL.md 不合规（changelog 合法）」：基线/修复均抛 SKILL_ENTRY_INVALID（绿）。
- 变异 M4：changelog 校验条件加 `false &&` → **2 failed | 1 passed**（回归仍绿），还原。
- 附查：PATCH 元数据 handler 已在开头调 `assertMetadataSchema`，无同类顺序问题，未改动。

## 二、证伪用例清单（tests/fixFe2Followup.test.ts，15 例）

| # | 用例 | 基线 7a64cea | 修复 b1a4d8d |
|---|---|---|---|
| 1 | cv-changelog paste 3000 → warning 2000 口径 | 红 | 绿 |
| 2 | 详情页 description paste 1500 → warning 1000 口径 | 红 | 绿 |
| 3 | SkillsView 创建 description paste 1500 → warning | 红 | 绿 |
| 4 | SkillsView 编辑 description paste 1500 → warning | 红 | 绿 |
| 5 | display_name paste 200 → warning 128 口径 | 红 | 绿 |
| 6 | 负向：未超限粘贴不提示 | 绿（对照） | 绿 |
| 7 | MINOR-2：250KB + 8×240KB → 版本总体积 + 禁提交 | 绿（补测） | 绿 |
| 8 | 预览默认关闭（开关/未渲染/提示） | 红 | 绿 |
| 9 | 开启预览立即同步渲染 | 红 | 绿 |
| 10 | 开启期间 300ms 防抖（flush 后旧、≥300ms 新） | 红 | 绿 |
| 11 | 关闭预览卸载 MarkdownView | 红 | 绿 |
| 12 | flush:post 缓存口径不变（版本合计 3.0 KB） | 绿（回归） | 绿 |
| 13 | 双违规 → VALIDATION_ERROR | 红 | 绿 |
| 14 | 回归：仅 entry 不合规 → SKILL_ENTRY_INVALID | 绿（回归） | 绿 |
| 15 | archived + 超长 → VALIDATION_ERROR | 红 | 绿 |

基线实跑：**11 failed | 4 passed**（`docs/evidence/fix_fe2_followup/baseline_red.txt`，rc=1）；
修复实跑：**15 passed**；MINOR-4 三例 `-t` 过滤单跑亦 3/3（自带 pinia+登录，不依赖前序残留状态）。

## 三、变异矩阵（worktree `.worktrees/t_e3c11b57_mut` @ b1a4d8d，逐一 `git checkout --` 还原）

| 变异 | 注入 | 结果 | 还原 |
|---|---|---|---|
| M1 | pasteGuard 警告条件 `false &&` | 5 failed / 1 passed（MINOR-1 全红，负向绿） | clean |
| M2 | 删除 cvSizeError 第三分支 | 1 failed（MINOR-2 用例必红） | clean |
| M3 | 预览 watch 取消防抖直接赋值 | 1 failed / 4 passed（防抖用例红） | clean |
| M4 | MSW changelog 校验 `false &&` | 2 failed / 1 passed（双违规+archived 红，回归绿） | clean |

原始输出：`docs/evidence/fix_fe2_followup/mutations.txt`。4/4 变异均被实质断言抓住。

## 四、四道门禁（修复分支实跑，原始输出落盘）

| 门禁 | 结果 | 原始输出 |
|---|---|---|
| vitest | rc=0，**42 文件 / 760 例全过**（745 既有 + 15 新增），54.44s | `docs/evidence/fix_fe2_followup/full_vitest.txt` |
| vue-tsc --noEmit | rc=0，零输出 | `docs/evidence/fix_fe2_followup/vue-tsc.txt` |
| eslint . | rc=0，**0 errors / 8 warnings**（全部为遗留：ProfileEditorView 591/647、RuntimeDetailView 676/683，本卡未触碰） | `docs/evidence/fix_fe2_followup/eslint.txt` |
| npm run build | rc=0，✓ built in 21.84s | `docs/evidence/fix_fe2_followup/build.txt` |

## 五、变更文件（git diff --stat 7a64cea..b1a4d8d）

```
src/directives/pasteGuard.ts    |  60 +++++++   （新增）
src/mocks/handlers/skills.ts    |  18 ++-     （MINOR-4 校验顺序）
src/views/SkillDetailView.vue   |  96 +++++--  （MINOR-1/2/3）
src/views/SkillsView.vue        |   6 +       （MINOR-1 指令挂载）
tests/fixFe2Followup.test.ts    | 367 ++++++  （新增 15 例）
```

## 六、合规声明

- **未改后端**：唯一涉及「后端语义」的改动是前端 MSW mock（`src/mocks/handlers/skills.ts`）的校验顺序，
  属前端测试基础设施；后端仓库零改动。
- **未 push**：全部提交仅在本地 worktree 分支 `v1.1.1/fix-fe2-followup`。
- 凭据：`.env` / `.env.production` 仅软链引用主仓，内容未读取、未记录。
- 既有体积守卫断言（fixFe2SkillPaste / fixFe2SkillLimits 等）逐字未动，745 例零回退。
- 不阻塞已通过的 FIX-FE2：本分支基于 7a64cea 增量，未回退任何已 approved 成果。
