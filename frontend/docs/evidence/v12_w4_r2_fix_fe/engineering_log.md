# 工程日志 — P2-1 前端收尾（t_32bc34ee）

日期：2026-11-28（UTC）｜profile：frontend_dev｜分支：`v1.2/w4-r2-fix-fe`

## 1. 任务链与范围

- 实现卡 t_9307e9af 两次尝试均预算耗尽（150/150 iterations），但**代码已提交 `18c5dd0`、真实浏览器冒烟已走完**（shot_01–15 + API 三段证据齐全，进度检查点见该卡 comment #371）。
- 本卡（t_32bc34ee）仅收尾：四门禁复跑取证 → 证据归档 commit → 环境清理 → complete。**未重做任何代码**（`git status` 干净，HEAD=18c5dd0，本卡只新增 docs/evidence/v12_w4_r2_fix_fe/）。

## 2. 代码提交（前卡落盘，禁重做，仅核实）

`18c5dd0` [fix] P2-1 已注销 Runtime 列表可达（7 files，+567/−34）：

- `src/api/types.ts` / `src/api/modules/runtimes.ts` / `src/api/modules/runtime-tags.ts`：RuntimeQuery 增 include_revoked/status 多值，list 与 listByTags 真正上送。
- `src/mocks/handlers/resources.ts`：mock GET /runtimes 镜像 fleet.py——默认排除 revoked、include_revoked=true 与 status 含 revoked 双通道、status 重复/逗号多值 OR + 400 INVALID_FILTER_VALUE。
- `src/views/RuntimeListView.vue`：状态筛选恢复「已注销」（选中服务端拉取、跨边界回第 1 页重拉），默认口径不变（D1 兜底过滤保留）；revoked 行入口「清理容器(write)/物理删除(write+超管)」进详情执行；软注销确认文案引导；revoked 行隐藏删除/重启/重建。
- `tests/runtimeRevokedReach.test.ts`（新增 19 例）+ `tests/runtimePurgeD1.test.ts`（C4 按本卡显式推翻、C1/C3 收窄到表格行、C2 文案同步）。

## 3. 四门禁（收尾卡在提交树复跑，新鲜证据）

环境：worktree `.worktrees/t_9307e9af`，node_modules 软链主仓，.env 在位（VITE_USE_MOCK=true 供 MSW 套件）。HEAD=18c5dd0af1fc53d896d610bc1fd4e86d9083ceb8，status_clean=0（见 gates_head.txt）。

| 门禁 | 结果 |
| --- | --- |
| vitest run | 904/904 passed（53 files）exit=0（= 基线 885 + 新增 19） |
| vue-tsc --noEmit | exit=0 零诊断 |
| vite build | exit=0，13.35s |
| eslint . | 0 errors / 8 warnings，与基线逐条相同（diff 验证 ESLINT_BASELINE_IDENTICAL） |

**vitest 首跑偶发归因**：首跑 904/904 全过，但 vitest 捕获 2 条 unhandled rejection（`ReferenceError: requestAnimationFrame is not defined`，@vue/runtime-dom transition leave 钩子），源文件 `tests/fixJourneyFe.test.ts`，exit=1。归因：该文件最后修改于 `25b96e8`（fix-j-fe 卡，远早于本分支基线），**不在本卡 diff**；同提交前卡 07:15 全量跑（vitest_prev_card.txt）零错误 exit=0；本卡同树复跑零错误 exit=0。结论：node 环境下 transition leave 异步 teardown 的时序偶发，非本卡引入，未改任何代码。终态证据以复跑全绿日志为准。

## 4. 冒烟环境与验收（前卡第一手执行，本卡核实证据完整性）

- **隔离环境**：PG 独立 schema `p21_smoke_eaf3360f`（flashagent 库内，镜像 e2e harness；SQLite 退役 + 新库缺 vector 扩展故走 schema 路线，FA_ALLOW_INSECURE_PG=1 测试逃生阀）；Console 127.0.0.1:18199（backend t_3b72b81b worktree，**生产心跳时序 15s/45s 不加速**）；vite 127.0.0.1:5273 真实后端模式；fake Node/Runtime WS 均 WELCOME（信封字段真源为 `type` 非 `message_type`，前卡已修正脚本；*.bad_envelope.jsonl 为修正前调试产物，不入库）。
- **验收走查**（映射见 README.md）：在线行基线（default=1/revoked=0/include_revoked=1）→ 筛选含「已注销」→ 软注销确认文案引导 → toast「已注销」→ **22s 后 API+UI 双证仍 revoked**（default=0、status=revoked=1、detail=revoked，不复活）→「已注销」筛选行入口 → revoked 详情 200 + deprovision 面板 → 清理容器执行成功（recent ops 可见 succeeded）→ 物理删除确认 → purge 后三口径 total=0、detail=None，默认与 revoked 列表均空。
- 证据：shot_01–15（shot_08 两张 sha256 相同去重保留一张）、api_baseline_online/api_after_revoke_22s/api_after_purge.txt、ws_wire_node/runtime.jsonl、console_serve/fake_node/fake_runtime/vite_dev.txt。

## 5. 凭据扫描

13 个真实秘密值（smoke.env 新旧两代 FA_MASTER_KEY/FA_SESSION_SECRET/FA_ADMIN_PASSWORD/FA_DATABASE_URL 及 PG 密码、state.json admin_password/device_credential/node_credential、worktree .env VITE_DEMO_PASSWORD）对全部候选文件（含 PNG 二进制）字节串匹配：**44/44 CLEAN，masked_replacements=0，real_value_hits=0**。smoke.env/state.json 本身不入库。

## 6. 上报项（不修，留记录）

**job-progress 命名路由缺失（既存缺口）**：`src/views/RuntimeDetailView.vue` L451/L496/L1039 三处 `router.push({ name: 'job-progress', params: { id } })`，但 `src/router/index.ts` 无该命名路由（operations 列表路由 name='operations'，无 /operations/:id 详情路由）；测试（provisioningF1/w4FixFe）以 stub 路由绕过。点击「查看进度」类入口会导航失败。前卡已拟跟进卡，本卡仅记录，不在本卡修。

## 7. 环境清理（宿主机纪律，已完成并复验）

- **进程**：按 /proc cmdline+cwd 核实归属后 SIGTERM 停止 Console(3380, 18199)、fake_node(10769)、vite 树(18025/18039/18040, 5273)；fake_runtime_p21 此前已自行退出。复验无残留进程，18199/5273 端口均释放。无浏览器守护进程残留。他卡进程（8252 uvicorn 18099、10748 ui12_finish fake_runtime）未动。
- **PG**：drop schema `p21_smoke_eaf3360f`（本卡冒烟，flashagent 库内）+ 孤儿库 `p21_smoke_967d7d60`（cleanup_notes.txt 记录）。复验时**新发现孤儿库 `p21_smoke_18aa552f`**：全 scratch 检索仅本卡系 `smoke.env.old_gen` 引用（前次尝试独立库方案遗留），drop 前 active_backends=[]、owner=flashagent_owner，确认无主后一并 drop。
- **复验终态**：residual_p21_dbs=[]、residual_p21_schemas=[]（p21_smoke% 全清）。详见 `cleanup_verify.txt`。

## 8. 纪律自查

- 禁重做代码 ✓（本卡零业务代码改动，仅证据归档）
- 检查点 commit、只 add 本卡路径 ✓（仅 docs/evidence/v12_w4_r2_fix_fe/）
- 禁 push ✓、禁改 main ✓（main 仍在 6dafed9）
- 环境进程/schema 用后即清 ✓（见 §7 复验）
