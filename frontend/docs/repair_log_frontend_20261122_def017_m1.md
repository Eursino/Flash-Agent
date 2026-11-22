# DEF-017 M-1 修复日志 — 预筛空模板静默绑定全局模板（MAJOR，2026-11-22）

- 任务：Kanban t_0fe505fe「[修复] FlashAgent 前端 - 预筛空模板静默绑定（MAJOR）」
- 缺陷来源：`docs/code_review_report_def017_fe_r1.md` §5 M-1（审查 HEAD d677fdd，approved=false 中的 MAJOR）
- 仓库：`frontend/flash-agent-frontend`，修复 commit `581e283`（未 push）
- 结论：**缺陷消除；5 新用例 + 419 基线全过（21 files / 424 passed）；三门禁一次全绿；真实后端浏览器冒烟 5 检查点全 PASS + wire 终裁绑定正确；宿主机零残留**

## 1. 缺陷与修复

缺陷：作用域预筛 0 模板时，`openCreate` 回退 `templates.value[0]`（全局 company-default），
而创建对话框下拉 options 只渲染 `visibleTemplates`（空）→ 下拉空白但模型已绑全局模板，
用户以为在给 runtime 配置，实际可提交全局作用域版本（危险误导）。

修复（`src/views/ConfigPublishView.vue`）：
1. **禁止静默回退**：`openCreate` 仅从 `visibleTemplates` 取值；预筛 0 模板时不打开版本对话框，
   明示警告「该作用域暂无模板，请先创建该作用域的模板…」并引导打开模板创建对话框
   （`openTplCreate` 已按预筛预选作用域类型+对象）。全库 0 模板同样明示引导。
2. **空态明示 + 引导按钮**：模板卡空态文案升级为「该作用域暂无模板 —— 配置版本必须基于该作用域的
   模板创建，不会绑定其他作用域（如全局默认）的模板。」+「先创建模板」按钮；
   新增 `refsLoading` 区分「加载中」与「真无模板」，避免加载期误显空态。
3. **下拉如实显示当前绑定**：创建对话框 options 改用 `createTemplateOptions`（与模型值同源；
   绑定不在可见集合时补充如实展示并标注「当前预筛作用域外」，绝不空白误导）；
   选中项 label 含模板名+作用域；补 placeholder「请选择配置模板」。
4. **范围明示**：预筛生效时对话框顶部 alert「已预筛 X：新建版本仅可选择该作用域的模板，
   不会绑定其他作用域（如全局默认）的模板。」
5. **fail-closed 兜底**：`submitCreate` 预筛生效时校验绑定模板作用域，越界即阻止提交并明示错误；
   「创建草稿」按钮在无绑定时禁用。

## 2. 回归用例（tests/configPublishEmptyScope.test.ts，5 例）

真实 SFC × Element Plus 挂载 + API spy 替身（镜像真实缺陷场景：全局 company-default + 已发布 v1 存在，runtime 作用域 0 模板）：
- E1 预筛 0 模板 → 空态明示 + 「先创建模板」引导按钮；
- E2 点「新建配置版本」→ 版本对话框不出现 / create 不被调用 / 警告逐字 / 模板对话框作用域预选；
- E3 引导闭环：预筛作用域建模板 → 再建版本，下拉如实显示且 options 恰为该作用域模板 →
  payload `template_id=tpl-new`（绝非 tpl-global）；
- E4 预筛有模板 → options 仅该作用域、选中项如实展示、提交绑定正确；
- E5 无预筛全库 0 模板 → 空态引导 + 模板创建默认 runtime 无预选对象 + 页头入口同样明示不静默。

测试技巧沉淀：EP 2.9 select options 常驻渲染于隐藏 popper，读 options 须经 wrapper 内 input 的
`aria-controls → contentId` 精确定位该 select 自己的列表（避免混入工具栏筛选项）。

## 3. 三门禁（本卡亲跑，一次全绿，输出重定向只读 tail）

| 门禁 | 结果 | 证据 |
| --- | --- | --- |
| lint（eslint .） | 0 error 0 warning | `evidence/def017_fe_m1/gate_lint.txt` |
| tsc（vue-tsc --noEmit） | 0 error | `evidence/def017_fe_m1/gate_tsc.txt` |
| vitest 全量 | 21 files / **424 passed** / 0 failed（419 基线 + 5 新） | `evidence/def017_fe_m1/gate_vitest.txt` |
| build | ✓ built in 11.86s | `evidence/def017_fe_m1/gate_build.txt` |

## 4. 真实后端浏览器冒烟（隔离实例，5 检查点全 PASS）

环境：alembic head(0006) + bootstrap 一次性 sqlite @ scratch（NFS 逃生阀 FA_DB_FS_GUARD_ENABLED=0），
uvicorn 127.0.0.1:18099 + vite 127.0.0.1:5173（进程级 env 覆盖，.env 未改；同 host 满足 SameSite=Lax）。
种子经真实 HTTP：runtime-m1-空作用域 + 全局 company-default 模板 + 全局草稿 v1（镜像审查复现前置）。

| # | 检查点 | 结果 | 证据 |
| --- | --- | --- | --- |
| 1 | 预筛 0 模板 → 空态明示 + 「先创建模板」引导；版本表如实显示全局 v1 | PASS | `01_empty_scope_guidance.png` |
| 2 | 点「新建配置版本」→ 警告逐字 + 仅开模板对话框（作用域预选）+ 无版本对话框/无 create | PASS | `02_no_fallback_guide_dialog.png` |
| 3 | 引导建模板 m1-闭环模板（POST 201）→ 模板卡（1）Runtime 作用域 | PASS | `03_template_created_in_scope.png` |
| 4 | 再建版本 → alert 范围明示 + 下拉如实显示「m1-闭环模板（Runtime）」+ options 恰 1 项无全局 | PASS | `04_version_dialog_honest_binding.png`（vision 复核一致） |
| 5 | 创建草稿 v1（POST 201）→ wire 终裁：template_id=da35a4b7（runtime 新模板）≠ 全局 984bc9fa | PASS | `05_draft_bound_to_scope_template.png` + `06_wire_verify.json` |

wire/日志：`07_uvicorn_access_log.txt`（POST runtimes/config-templates/config-versions 201 + 按新模板 id 过滤刷新）、
`08_journey_checkpoints.json`（DOM 断言逐字）、`probe/`（setup/serve/seed/verify/secret-scan 脚本，凭据仅从 scratch 读取不回显）。
真秘密值扫描：19 件证据 hits=[] **CLEAN**。

## 5. 清理（宿主机零残留）

两个后台进程按 PID kill（process_manage，不用 pkill -f）；smoke.db/-wal/-shm + creds.json + seed_ids.json 已删；
18099/5173 端口 DOWN、无冒烟进程；浏览器页面释放。.env 未改。

## 6. Commit 清单（未 push）

| commit | 内容 |
| --- | --- |
| `581e283` | fix：M-1 修复（ConfigPublishView.vue）+ 5 视图级回归用例 |
| 本日志 commit | docs：证据 19 件（截图 5 + wire/日志/检查点 3 + 门禁 4 + probe 脚本 7）+ 工程日志 |
