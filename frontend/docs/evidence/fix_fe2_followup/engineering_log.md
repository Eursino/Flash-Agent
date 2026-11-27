# [FIX-FE2-FOLLOWUP] t_e3c11b57 工程日志（D5 复审遗留 4 MINOR）

- 分支：`v1.1.1/fix-fe2-followup`（worktree `.worktrees/t_e3c11b57`），基线 `v1.1.1/fix-fe2` @ 7a64cea
- 修复 commit：**b1a4d8d**；证据 commit：见本目录落盘后的 docs commit
- 日期：2026-11-27（UTC）

## 隔离作业

- 主仓 `frontend/flash-agent-frontend` HEAD 不动（`v1.1.1/fix-fe` @ bfe2d8b）。
- `v1.1.1/fix-fe2` 分支被 t_d4ee986e worktree 占用 → 另开 `v1.1.1/fix-fe2-followup`。
- 三个 worktree：
  - `.worktrees/t_e3c11b57`：修复分支（作业）
  - `.worktrees/t_e3c11b57_base`：detached 7a64cea（RED 基线，仅放入同一测试文件）
  - `.worktrees/t_e3c11b57_mut`：detached b1a4d8d（变异注入，逐一 `git checkout --` 还原）
- `node_modules` / `.env` / `.env.production` 均软链主仓；凭据内容未读取。

## 实现要点

1. **pasteGuard 指令**（MINOR-1）：Vue 指令挂在 el-input 组件根节点（dirs 与 attrs 透传路径不同：
   data-test 经 inheritAttrs:false 落到内层原生控件，dirs 仍落到组件根 DOM）。
   根节点捕获阶段监听 paste（原生控件冒泡必经），WeakMap 存 handler 供 unmounted 解绑。
   只提示不改截断——上限已与后端一致，无夹缝。
2. **预览状态机**（MINOR-3）：`cvPreviewOn`（默认 false）+ `cvPreviewSource`（防抖快照）分离；
   开启瞬间同步一次避免首次空白；300ms 防抖定时器在弹窗关闭 / resetCvForm / onBeforeUnmount 三处清理。
   字节汇总 computed → ref + `watch([skill_md, files.map(body)], …, { flush:'post', immediate:true })`，
   cvSizeError 改读缓存 ref，三段文案逐字不变（既有守卫断言零改动）。
3. **MSW 顺序**（MINOR-4）：changelog schema 块整体上移至 archived / entryErr 之前；
   PATCH 元数据 handler 已有 assertMetadataSchema 前置，无需改。

## 测试 harness 踩坑（本卡实测）

- el-input 的 `data-test` 透传到**原生 input/textarea 本身**：取原生控件时先判元素自身类型，
  再 fallback `querySelector('input, textarea')`，否则对原生控件再 query 得 null。
- el-dialog 关闭后 DOM 保留（v-show）：「对话框关闭」不能以 `querySelector === null` 判定，
  改以业务结果（文件行入草稿表格）为保存成功判据。
- 挂载前先 `setActivePinia + login` 再 mount（skillDetailView.test.ts 范式），
  避免视图首载请求撞 401 的竞态导致偶发「详情页就绪」超时。
- 直调 API 的用例（MINOR-4）必须自带 pinia + 登录：否则依赖前序挂载用例残留的 activePinia，
  `-t` 过滤单跑时 api client 错误路径抛 `getActivePinia()` 而非 ApiError（M4 首跑 3 红的假象根因）。

## 证伪与变异

- 基线 RED：同一测试文件放入 t_e3c11b57_base 实跑 → **11 failed | 4 passed**（rc=1）。
  4 绿 = 负向对照（#6）+ MINOR-2 补测（#7，分支基线已存在）+ 两条回归守卫（#12/#14）。
- 修复 GREEN：15/15；MINOR-4 `-t` 单跑 3/3。
- 变异 M1–M4 全部被实质断言抓住并还原（详见 mutations.txt 与收口报告第三节）。
  MINOR-2 的红证据即任务书指定的「删第三分支 → 用例必红」（M2：1 failed）。

## 门禁（修复分支最终实跑）

- vitest：rc=0，42 文件 / **760 例**（745 既有零回退 + 15 新增），54.44s
- vue-tsc --noEmit：rc=0
- eslint .：rc=0，0 errors / 8 warnings（ProfileEditorView 591/647、RuntimeDetailView 676/683，均遗留未触碰）
- npm run build：rc=0，21.84s

## 落盘清单

- `baseline_red.txt`：基线 11 红原始输出
- `full_vitest.txt` / `vue-tsc.txt` / `eslint.txt` / `build.txt`：四门禁原始输出
- `mutations.txt`：M1–M4 注入/结果/还原记录
- 收口报告：`docs/fix_report_v111_fix_fe2_followup.md`
