# 工程日志 — [v1.3][FE-RETIRE-DELETE-FIX2] R2 残留 3 MINOR 微修（收尾）

- **任务**：t_5b3b5688（修复审查 t_3795d6a3 R2：approved=true，0B/0MAJOR/3MINOR/5INFO；人类口径缺陷清零卡）
- **日期**：2026-11-29
- **分支**：`v1.3/retire-delete-fe-fix2`（从基线 `v1.3/retire-delete-fe-fix` HEAD **4a672b6** 新建，独立 worktree `.worktrees/t_5b3b5688`；main 未动、未 push）
- **提交**：**452474d**（MINOR-1/3 功能 + 7 新增证伪/承重用例）→ 证据 commit（本日志 + 证据包）
- **契约**：`tests/contract-snapshot/openapi.json` md5 **9ac54d25cb1dde8aaa26be6beb2fe98d** 保持不变（零契约改动）

## 修复点

### MINOR-1 模板 409 对话框消费后端新 guidance（逐字同源）
- 根因：TEMPLATE_IN_USE 409 对话框硬编码 v1.2 旧口径（「配置审计链…改用其他模板」），未消费后端 bd6bc94 更新后的 message/guidance（「先退役→删除→删尽后删模板」）。
- 修复（`src/views/ConfigPublishView.vue`）：
  - `inUseInfo` 增 `message`/`guidance` 字段；409 分支改存 `e.message` + `details.guidance`。
  - 对话框标题区渲染 `inUseInfo.message`（`data-test="template-inuse-message"`），指引段渲染 `inUseInfo.guidance`（`data-test="template-inuse-guidance"`）；guidance 缺失时兜底常量 `TEMPLATE_INUSE_GUIDANCE_FALLBACK`（逐字 = 后端 guidance，脚本对拍 True）。
  - `removeTpl` 二次确认文案同步新口径；tooltip 已知态结论句改「先退役可退役的版本，再逐个删除，版本删尽后即可删除本模板」。
- 同源配套：`src/mocks/handlers/config.ts` 409 message/guidance 逐字镜像后端 bd6bc94 `delete_template`（:512-548，脚本对拍 mock message/guidance 均 True）；`src/api/modules/config.ts` `templates.remove` 注释更新。
- 后端真源取法：`git show bd6bc94:console/services/config_service.py`（同步 `def delete_template`，guidance 为括号包裹多段字面量）。

### MINOR-3（任务卡第 2 项）首屏 loading 误显示「加载失败」→ 三态区分
- 根因：`fullVersionRefs=null` 同时表示「未加载」与「加载失败」，tooltip 一律走失败文案，首屏聚合进行中即误报失败。
- 修复：新增 `templateRefsState: 'loading' | 'error' | 'ready'`；`loadTemplateVersionRefs()` 入口置 loading、成功置 ready、catch 置 error。未知态 tooltip 按状态分流：loading →「版本引用加载中，为安全起见暂时禁止删除（加载完成后自动更新）」；error → 原失败文案保留。**fail-safe 语义不变**（未知/失败一律置灰，权威判定仍为后端 409）。
- 刷新（二次加载）期间保留旧已知聚合结果（stale-but-known），仅首屏 null 时走 loading 分支——浏览器复验两种路径均覆盖。

### MINOR-2（任务卡第 3 项）证据截图重拍
- R2 实测前卡 3 张截图 md5 全同（a840a06dfe196a1f06de0fd473b8f2d3，51409 B×3）失效。本卡真实 Chromium 重拍 **6 张差异化截图**（置灰+tooltip / loading / 加载完成自动更新 / fail-safe / 真实 409 对话框 / 翻页 page2），md5 各异（见 `screenshot_md5.txt`），每张经 vision 逐张核验画面与场景一致。

## 证伪（基线红 → 修复绿）
- 方法：临时 detached worktree @ **4a672b6**（`.worktrees/t_5b3b5688_base`），仅拷入两份更新后的测试文件，跑同一套用例。
- **基线：7 failed / 58 passed（65）** —— 红的全是新增/更新证伪点：def017 409 对话框新口径×1 + WIRE message/guidance 逐字×2 + VIEW 对话框逐字/兜底/tooltip 结论句×3 + 首屏 loading 不误报失败×1。
- **修复：65/65 全绿**（同两文件，15.49s）。fail-safe 承重用例（真失败仍置灰+失败文案）两侧皆绿。
- 日志：`docs/evidence/v13_retire_delete_fe_fix2/falsification_baseline_4a672b6.txt` / `falsification_fix_452474d.txt`。

## 门禁（修复侧，全绿）
| 门禁 | 结果 |
|---|---|
| vitest 全量 | **1105 passed (1105)**（基线 1098 + 7 新增），exit 0 |
| vue-tsc --noEmit | **0 错误** |
| vite build | ✓ built in 12.72s |
| eslint . | **0 errors / 8 warnings**（与基线一致） |
| 三护栏（apiClient/channelContract/configPublishRefreshRefs） | **39/39** |
| 契约 md5 | 9ac54d25cb1dde8aaa26be6beb2fe98d 保持 |
| 入库树 symlink | `git ls-tree -r HEAD \| grep 120000` = 0 |

日志：`gate_vitest_full.txt` / `gate_vue_tsc.txt` / `gate_build.txt` / `gate_eslint.txt` / `gate_guardrails.txt`。

## 真实浏览器复验（vite dev :5194，MSW mock，真实 Chromium/CDP，1600x1000）
- 6 场景全过：筛选态 5/5 置灰+新口径 tooltip；首屏 loading 文案（无「加载失败」）；聚合完成自动转已知态；fail 模式 5/5 置灰+失败文案；**真实 MSW 409**（竞态：视图聚合后他方新建引用）对话框 message/guidance 逐字=True、旧口径 absent=True；105 版本跨页聚合（第 2 页引用不遗漏，tooltip「等共 105 个版本」）。
- 场景注入与断言明细：`browser_verification.txt`（loading/fail 经浏览器运行时 XHR 包装注入，不改源码；409 为真实 mock 后端响应）。

## 踩坑记录
1. **应用走 axios/XHR 而非 fetch**：浏览器注入 fetch 包装无效，须包装 `XMLHttpRequest.prototype.open/send`（MSW 亦在 XHR 层拦截，后包装者先生效）。
2. **MSW 内存响应极快**：fail 场景「send 后 50ms abort」来不及（响应已回），改为不发请求直接派发 error 事件触发 axios 网络错误路径。
3. **刷新≠首屏**：refreshAll 期间旧聚合仍在（stale-but-known），loading 分支只在组件首挂（fullVersionRefs=null）出现；浏览器取证须 SPA 路由离开/返回重挂载，不能整页 reload（MSW 会话重置）。
4. **el-message-box 确认按钮文案是「删除」不是「确定」**（removeTpl 自定义 confirmButtonText），且动画期间点击可能落空——按 `.el-button--primary` 定位更稳。
5. **mock API 响应信封不一致**：列表 GET 返回扁平 `{items,total}`，POST 创建返回 `{data:{...},request_id}`——程序化种子须按实际响应取字段。
6. 演示口令以仓内 `.env` 实际值为准（`.env.example` 示例值与运行值不同，示例值登录 401）。

## 纪律
- 微卡禁扩大：仅改 5 个本卡文件（视图/mock/api 注释/两测试），未触碰契约、生成类型、无关模块。
- 检查点 commit（452474d 功能+测试 / 证据 commit）；只 add 本卡路径；未 push、main 未动。
- 临时资源用后即清：基线 detached worktree 删除；dev server（:5194）停止；MSW 演示数据为内存态随进程销毁。
- 审查后由 lead 合入。