# 工程日志 — [收尾] FlashAgent 前端 vision UI 提交归档（t_1d7c7869）

日期：2026-11-24（UTC）· 执行：frontend_dev · 接力前序：t_70312917（预算耗尽，诚实未 complete）

## 1. 提交（只 add 本卡路径，主树他卡改动未碰）

- 提交前扫描：`git diff` 他卡标记（SEC-007 / UI-12 / M-09 / AUD-00 / HighRiskConfirm / confirmation）**0 命中**。
- **`b78f551ec81039467d8d50fa6e10ec21d2bda049`** `feat(ui): Provider vision 能力声明 + 双模型配置 UI（t_fd917460 契约配套）`
  - 分支 `t_70312917`（worktree `.worktrees/t_70312917`），父 `798b05ff6771a400cb0cd0e7d30ae8d6923b4fa7`，**未 push**。
  - **13 files changed, 2390 insertions(+), 10 deletions(-)**：
    9 修改（configSchema.ts / api/types.ts / ConfigBodyEditor.vue / ProviderView.vue / RuntimeDetailView.vue / ChannelView.vue / mocks/db.ts 等）+ 4 新增（utils/visionContract.ts / components/VisionRouteEditor.vue / tests/visionContract.test.ts / tests/fixtures/golden_vision.json）。
- 主工作区 main @ `ffb4493` 脏（SEC-007 等并行卡在途），全程未触碰。

## 2. 三门禁（b78f551 纯状态重跑，重定向只读 tail）

证据：`gates_meta.txt` / `gates_build.txt` / `gates_lint.txt` / `gates_test.txt`
（started 2026-11-24T09:15:41Z，ended 09:17:28Z；STATUS 仅 `?? node_modules`；VITE_USE_MOCK=true）

| 门禁 | rc | 耗时 | 结果 |
|------|----|----|------|
| build（vite build） | 0 | 60s | ✓ |
| lint（eslint） | 0 | 17s | ✓ 0 error |
| test（vitest run） | 1 | 30s | **517 passed / 2 failed (519)**，Test Files 1 failed / 22 passed (23) |

2 例失败全部位于 `tests/channelContract.test.ts`（外部契约漂移，见 §3），其余 22 个测试文件全绿（含本卡新增 visionContract 36 validate / 21 parse_vision / 14 route 探针）。

## 3. 契约漂移核实与归因（如实记录，未伪造、未越界修改）

失败用例：
1. `每个类型的键集 / 类型 / 默认值 / 范围 / deprecated 标记一致` — `wecom.allowed_users.description`：前端镜像 `允许触发的企微 userid 白名单；空表示不限制用户` vs 磁盘契约 `…**留空 = 未配置（fail-closed）**：拒绝全部入站并回执…（需求 §6.4）`。
2. `settings-schema 响应镜像与内联契约深度相等（含 JSON Schema 片段）` — 契约侧 4 类型新增 `creation_defaults`（openapi.json 行 1320/8018/8056/8125/8194），前端镜像 `src/utils/channelContract.ts` 无该键（grep 0 命中）。

先存性双证据：
- 前序 Profile 卡归档日志 `docs/evidence/profile_inline/head_channel_clean_798b05f.txt`（ffb4493）：干净 HEAD 798b05f 同样 2 failed | 13 passed (15)。
- 本卡 detached worktree `.worktrees/t1d7_base` @ 798b05f 实跑 `test:channel`：**2 failed | 13 passed (15)**，断言文本逐字一致（`baseline_meta.txt` / `baseline_channel_798b05f.txt`，09:17:45Z）。

时序：磁盘契约 `docs/contracts/openapi.json` mtime 2026-11-24 08:36（AUD 修复批落盘）晚于前序门禁 07:35；`channelContract.ts` 本卡未改、主树该文件亦无在途脏改。白名单「留空 = 不限制」旧文案在 798b05f 基线 ChannelView.vue 行 301/469/479 即存在，同属外部漂移。

**lead 指令（2026-11-24 运行中送达）：channelContract 2 例漂移由 M-09 FE 接力卡 `t_e5d35f5e` 统一同步后端 openapi 镜像；本卡勿重复改该文件，rebase 后其自解。** 本卡遵照执行：`src/utils/channelContract.ts` 零改动，漂移归因记录于此，待 t_e5d35f5e 同步后重跑自解。

## 4. 浏览器冒烟

8/8 检查点 PASS，详见 `SMOKE_REPORT.md`（vision 声明 / 纯文本警告 / 双模型绑定三类证据齐全，截图 8 张 + 逐字文案）。

## 5. 环境发现（非代码缺陷，已验证）

1. **MSW Service Worker 空闲被杀**：浏览器调用间隔数分钟后 SW 终止，`/api/v1/*` 回落 index.html、内存 sessions 丢失。对策：单调用内连续操作 + 整页重载后等 `navigator.serviceWorker.controller` 就绪再登录；全程 SPA 导航。
2. **.env 口令带引号**：`VITE_DEMO_PASSWORD="***"`，`vite.loadEnv` 会去引号；朴素 `split('=')` 解析会把引号带入口令导致 401。核对方式：长度 + SHA-256 前缀（不回显明文）。
3. **headless rAF 停摆导致对话框「关不上」**：保存成功后 Vue 状态 `dialogVisible=false`（经 `__vueParentComponent.setupState` 实证）、toast 已出，但 el-dialog 的 dialog-fade leave 过渡依赖 rAF，headless 非前台页 rAF 停摆 → 对话框滞留 DOM 数十秒至数分钟。**`Page.bringToFront` 后 0.5s 内正常关闭**。submit 逻辑与 798b05f 基线逐行一致（本卡 diff 未触碰），判定为测试环境现象，非 UI 缺陷。
4. 截图统一 CDP `Page.captureScreenshot` + base64 落盘 + 重试；`Emulation.setDeviceMetricsOverride` 会触发超长整页截图，弃用。

## 6. 清理

- dev server（pid 21229/21471，127.0.0.1:5173）终止；浏览器冒烟会话关闭。
- 基线 worktree `.worktrees/t1d7_base` 移除（`git worktree remove`）。
- 本卡 scratch 产物（t1d7_* 脚本/日志/截图）删除；他卡 scratch（t703/、ui12_* 等）未动。
- 冒烟临时改绑（财务通道 → rt-dev-01）已还原 rt-fin-01；mock 内存态随 server 终止丢弃。

## 7. 交付物

- 代码提交 `b78f551`（未 push，待审查/合并流程）。
- 归档提交（本目录 16 件：8 截图 + 4 门禁证据 + 2 基线证据 + 冒烟报告 + 本日志；日志按仓库惯例以 .txt 入库，提交哈希见 git log，避免自引用）。