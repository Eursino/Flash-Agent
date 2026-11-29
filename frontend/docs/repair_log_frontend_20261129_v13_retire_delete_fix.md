# 工程日志 — [v1.3][FE-RETIRE-DELETE-FIX] 模板删除置灰全量判定 + 3 MINOR

- **任务**：t_d7910fb5（修复审查 t_54dc6590 R1：0B/1MAJOR/3MINOR/5INFO，approved=false）
- **日期**：2026-11-29
- **分支**：`v1.3/retire-delete-fe-fix`（从基线 `v1.3/retire-delete-fe` HEAD **8706cce** 新建，独立 worktree `.worktrees/t_d7910fb5`；main 未动、未 push）
- **提交**：**011a1c5**（功能修复）→ **d1361d2**（18 新增证伪/承重用例）→ 证据 commit（本日志 + 证据包）
- **契约**：`tests/contract-snapshot/openapi.json` md5 **9ac54d25cb1dde8aaa26be6beb2fe98d** 保持不变（零契约改动）

## 修复点

### MAJOR-1（阻断）模板删除置灰只看当前页/筛选 → 全量版本引用判定
- 根因：`templateVersionRefs` 只聚合当前页（page_size=20）/筛选后的版本列表；按模板筛选时其它被引用模板「删除」误显示可删、原因 tooltip 消失（R1 实测 4/4，违反需求 §A.4）。
- 修复（`src/views/ConfigPublishView.vue`）：
  - 新增 `fullVersionRefs` + `loadTemplateVersionRefs()`：`GET /config-versions` 以 `page_size=100` 循环翻页拉取**全量**版本（`out.length >= res.total` 终止，`pageNo >= 1000` 死循环上限），本地按 `template_id` 聚合。不新增/不改 API 契约。
  - `templateVersionRefs` / `templateDeleteProtectedHint` 改读全量聚合；tooltip 列前 8 条版本清单（`v{n}（{status}）`）+ 总数。
  - **fail-safe**：加载失败/未加载（`fullVersionRefs=null`）→ 所有模板删除置灰 + 专用安全文案；权威判定仍为后端 409 `TEMPLATE_IN_USE` 兜底。
  - 全量引用随 `loadRefs()` 加载（与当前页/筛选解耦）；8 处版本写操作（删版本/退役/新建/编辑×2/校验/发布×2/回滚）统一走 `reloadVersionData() = Promise.all([list.reload(), loadTemplateVersionRefs()])`，删尽最后版本后模板即时转可删，无需 F5。
  - 模板筛选 select 加 `data-test="template-filter"`（测试 hook）。

### MINOR-2 退役按钮无前置置灰
- 新增 `retireRuntimeRefs()` / `retireProtectedHint()`：已知 Runtime 三引用（desired/applied/last_good）→ `version-retire-protected` 置灰 + tooltip（文案与后端 `_version_runtime_reference_blocker` 逐字同源）。活跃灰度无批量端点 → 保留后端 409 `VERSION_RETIRE_PROTECTED` 对话框兜底。

### MINOR-3 视图重复维护退役状态清单
- 删除视图内 `RETIRABLE_VERSION_STATUSES` 常量，统一消费 `stateMachine.isRetirableVersion`（单一事实源）；新增与后端 `VERSION_LIFECYCLE_TRANSITIONS`（bd6bc94）逐字等价用例。

### MINOR-4 mock 与后端不同源
- `src/mocks/handlers/config.ts`：CANARY_ACTIVE message 逐字化「该版本是活跃灰度的目标版本」（不再自数灰度条数）；`versionRetireBlockers` 顺序改 Runtime→灰度，镜像后端 `version_retire_blockers`（delete 顺序本已同源，不动）。

### INFO-1 发布成功兜底文案自数 ids
- `publishSuccessText` 兜底改中性「发布成功」（canary 场景自数 ids 会误报影响面）。

## 证伪（MAJOR-1 基线红 → 修复绿）
- 方法：临时 detached worktree @ **8706cce**，仅拷入两个新测试文件（`v13RetireDeleteFe.test.ts` / `configVersionDelete.test.ts`），跑同一套用例。
- **基线：10 failed / 39 passed** —— 红的全是新增证伪用例：MAJOR-1×3（筛选态/跨页 page_size cap 20/fail-safe）+ MINOR-2×3（desired/applied/last_good）+ MINOR-4×3（文案逐字/retire 409/blocker 顺序）+ INFO-1×1。
- **修复：49/49 全绿**（同两文件）。承重/回归/边界用例（删尽转可删、无引用退役可点、MINOR-3 等价+五态消费）两侧皆绿。
- 日志：`docs/evidence/v13_retire_delete_fe_fix_r1/falsification_baseline_8706cce.txt` / `falsification_fix_d1361d2.txt`。

## 门禁（修复侧，全绿）
| 门禁 | 结果 |
|---|---|
| vitest 全量 | **1098 passed (1098)**（基线 1080 + 18 新增），exit 0 |
| vue-tsc --noEmit | **0 错误** |
| vite build | ✓ built in 12.67s |
| eslint . | **0 errors / 8 warnings**（与基线一致） |
| 三护栏（apiClient/channelContract/configPublishRefreshRefs） | **39/39** |
| 契约 md5 | 9ac54d25cb1dde8aaa26be6beb2fe98d 保持 |

日志：`gate_vitest_full.txt` / `gate_vue_tsc.txt` / `gate_build.txt` / `gate_eslint.txt` / `gate_guardrails.txt`。

## 真实浏览器复验（vite dev :5185，MSW mock，5 模板/9 版本）
- 无筛选：模板删除置灰 **5/5** ✅
- **按财务组模板筛选：其它 4 个被引用模板仍全部置灰**（基线 4/4 误显示可删 → 修复 4/4 正确置灰）✅；hover 研发组模板 tooltip 逐字含全量版本清单「仍被 1 个配置版本引用（v1（已应用））」✅
- MINOR-2：已应用·生效中 v2（Runtime 引用）退役置灰；已发布无引用 v1 退役可点 ✅
- 清筛选恢复 9 版本，置灰判定不变 ✅
- 证据：`browser_verification.txt` + 3 截图（filtered/tooltip/nofilter）。

## 踩坑记录
1. **worktree `.env` 悬空 symlink**：主仓无 `.env`，`ln -s ../../../.env` 悬空 → vitest 登录「密码不能为空」（8 红 + 11 skipped 纯 env 缺失，非改动引入）。绕行：`set -a && . ./.env.example && set +a` 注入进程环境（Vite 读进程 `VITE_*`），不写任何新凭据文件。
2. **worktree `node_modules` symlink 深度错**：`../../../node_modules` 实际指向不存在的 `frontend/node_modules`（vitest 靠 Node 向上查找侥幸可跑）；vite dep optimizer `mkdir node_modules/.vite/deps_temp_*` ENOENT → 页面空白。修正为 `../../node_modules` 后 dev server 正常。
3. **MSW mock 会话在内存**：整页 reload 重置 sessions map（cookie 仍在但 401）→ 浏览器验证须登录后走 SPA 导航（真实表单登录），不得整页刷新。
4. `.env.example` 口令值带引号：shell source 会剥引号，程序化读取须自行 strip，否则 401。
5. patch 模糊匹配曾改动既有 B4 断言字符串 → 立即逐字还原（承重断言不可漂移）。
6. 证据日志用 `.txt` 后缀（`.gitignore` 排除 `*.log`）。

## 纪律
- 检查点 commit（011a1c5 功能 / d1361d2 测试 / 证据）；只 add 本卡路径；未 push、main 未动。
- 临时资源用后即清：基线 detached worktree 已删除；dev server（:5185）已停。
- 审查后由 lead 合入。