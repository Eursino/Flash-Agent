# [FIX-FE2] t_d4ee986e 工程日志（D5 + D6）

- 分支：`v1.1.1/fix-fe2`（worktree `.worktrees/t_d4ee986e`），基线 `25b96e8`
- 修复 commit：**0824684**
- 日期：2026-11-27（UTC）

## D5 根因结论（回应 lead 取证备注）

lead 备注假设「裁剪点在 JS 层（watcher/computed/保存前 slice/提交截断）或 el-input 全局 maxlength」。
**真实浏览器复现（vite 5199 + MSW，CDP Input.insertText 模拟粘贴）反证该假设**：

| 取证 | 操作 | 结果 |
|---|---|---|
| A | skill_md 粘贴 60032 字 | textarea 与 v-model 均 60032，**即时不裁剪**；maxlength=null |
| B | changelog 粘贴 3000 字 | **即时裁剪到 2048**（原生 maxlength，静默、无计数器） |
| C | A 的草稿提交后回读 | version=3，body 60032 完整，sizeBytes 60050，**保存后不裁剪** |
| D | 元数据 description 粘贴 1500 字 | **即时裁剪到 1024**（原生 maxlength，静默） |
| E | skill_md 粘贴 307217 字（>256KB） | 不裁剪；提交被服务端 **400 显式拒绝**（request_id 9ef50a43-…） |

- JS 层五路排查（watch/computed/提交前 slice/main.ts 全局配置/EP 组件改写）均无裁剪逻辑；
  EP 2.14.8 仅在 `countGraphemes && maxlength!=null` 时 JS 截断，本项目未传 countGraphemes。
- **精确裁剪点 = changelog/description 等受限字段的模板原生 maxlength**（2048/1024），
  且宽于后端真实限额（schemas.py：changelog 2000 / description 1000）→ 夹缝内提交还会 422。
- 「skill 通过接口不受字数限制」相对成立：正文上限 262144B 远大于常规粘贴量；
  但 changelog/description 有真实后端限，前端旧值与之不一致。
- 人类感知的「粘贴被裁剪」即 B/D 类受限字段的静默原生截断；正文本身从未被前端裁剪。

## D5 修复（不静默裁剪，与 API 对齐）

1. `skillDisplay.ts` 新增契约常量（注释标注后端出处）：changelog 2000 / description 1000 /
   display_name 128 / 单文件 256KB / 版本 2MB + `utf8ByteLength`（TextEncoder，与 `len(body.encode('utf-8'))` 同口径）。
2. 受限字段 maxlength 全部换常量并加 `show-word-limit`（SkillDetailView 新建版本/元数据编辑、
   SkillsView 创建/编辑对话框）→ 截断可见，不再静默。
3. 正文（skill_md / 附属脚本）**保持无 maxlength**，新增实时体积计数 + 超限显式报错：
   `cv-skill-md-size`/`cv-size-error`（单文件 256KB、版本合计 2MB，禁提交）、
   `fe-body-size`/`fe-size-error`（saveFileEditor 拦截）→ 超限在编辑期可见，而非提交后 400。
4. MSW 补 changelog≤2000 校验（400 VALIDATION_ERROR / string_too_long / loc body.changelog，
   镜像 pydantic），消除 mock 放行夹缝。
5. 不改配置类字段 128/500（既有测试以其为选择器）；不改后端文件。

## D6 根因与修复

- 根因：`navigator.clipboard.writeText` 仅在安全上下文可用；`http://192.168.112.55`（HTTP IP）
  下 `navigator.clipboard === undefined`，4 处调用点 catch 后仅 warning，无回退 → 复制失败。
- 修复：新增 `src/utils/clipboard.ts` `copyText()`（clipboard API 优先 → 临时 textarea
  select + `document.execCommand('copy')` 回退；返回 boolean、不抛异常、不记日志——
  一次性令牌只进剪贴板，与后端审计口径一致）。收敛 4 调用点：
  TokenOnceDialog（token/部署命令）、ConfigBodyEditor（profile_id）、ConfigPublishView（backfill 命令）。
  双通道失败时明确「自动复制失败，请手动选择复制」引导。

## 证伪用例（基线红 → 修复绿）

基线隔离 worktree（`--detach 25b96e8`，scratch/fix-fe2-baseline）运行同一批测试：

| 文件 | 基线 25b96e8 | 修复 0824684 |
|---|---|---|
| tests/fixFe2SkillPaste.test.ts（10 例） | **9 failed**（maxlength 2048≠2000、无计数器、无体积守卫、mock 放行 2001）/ 1 passed | 10/10 ✓ |
| tests/fixFe2Clipboard.test.ts（9 例） | **套件级 FAIL**：`Failed to resolve import "@/utils/clipboard"`（基线无回退工具） | 9/9 ✓ |
| tests/fixFe2SkillLimits.test.ts（2 例） | 基线无导出（修复新增能力） | 2/2 ✓ |

基线原始输出：`scratch/baseline_red.txt`（9 failed | 1 passed + 1 suite error）。
注：jsdom 原生 value setter 绕过 maxlength，真实粘贴截断以浏览器取证 B/D 为准；
jsdom 侧断言 maxlength 属性值 + 计数器可见性（修复的可测保证）。

## 门禁（修复分支，全量）

| 门禁 | 结果 |
|---|---|
| vitest run（全量） | **41 files / 745 tests 全过**（基线 724 + 新增 21），20.26s |
| vue-tsc --noEmit | ✓（build 脚本内置，0 错误） |
| vite build | ✓ built in 12.42s（chunk 体积警告为既有） |
| eslint . | **0 errors**，8 warnings 均在未触碰文件（ProfileEditorView/RuntimeDetailView，既有） |

原始输出：scratch/full_vitest.txt、scratch/build.txt、scratch/lint.txt。

## 变更文件（commit 0824684）

新增：src/utils/clipboard.ts、tests/fixFe2Clipboard.test.ts、tests/fixFe2SkillPaste.test.ts、
tests/fixFe2SkillLimits.test.ts、docs/evidence/fix_fe2/d5_root_cause.md
修改：src/utils/skillDisplay.ts、src/views/SkillDetailView.vue、src/views/SkillsView.vue、
src/components/TokenOnceDialog.vue、src/components/ConfigBodyEditor.vue、
src/views/ConfigPublishView.vue、src/mocks/handlers/skills.ts

## 遗留（不属本卡，供 lead 路由）

- SkillsView name 前端 64 vs 后端 schema 200（保留 64，服务层 slug 正则更严）；
  slug 正则前端不允许下划线、后端 `^[a-z0-9][a-z0-9_-]{1,62}$` 允许 → 如需放开另立卡。
- 真实后端（192.168.112.55）未在本环境可达（localhost:8000 拒绝连接），
  正文超限文案以 MSW 镜像 + 后端源码静态核对为准；部署后建议运维抽验一次 >256KB 粘贴。