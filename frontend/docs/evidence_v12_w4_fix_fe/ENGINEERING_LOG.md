# W4-FIX-FE 收尾工程日志（t_720d278a）

- 分支：`v1.2/w4-fix-fe`（未 push；main 未动 @ 45ff144）
- 基线：`bb53b5c`（前卡 t_b0733503 证伪用例 commit，禁重做，本卡未改证伪用例结构）
- 修复 commit：`4fb2555`（前卡 WIP 8 文件落盘，本卡核实后提交）
- 证据 commit：哈希见 git log（本目录）

## 范围（仅收尾，未重做证伪用例）

前卡 t_b0733503 预算耗尽：证伪用例已 commit（bb53b5c，17 例：P3-1 容量口径 3 + P3-2 错误列 1 + manual_fallback 镜像文案 7 + MSW 集成 3 + 渲染面板 2 + S4 卷命令派生回归守卫 1），修复代码遗留 WIP。本卡：核实 WIP → commit → 四门禁 → 证据归档。

## WIP 核实（git diff 逐文件审阅，8 文件 +152/-50）

1. **P3-1 容量活跃受管口径**
   - `src/utils/provisioning.ts`：新增 `activeManagedCount(rows, nodeId, excludeRuntimeId)`（镜像 backend 45eb61d `provision_service.managed_runtime_count`：同 Node 且 status != revoked 的 Runtime 行，排除待供给目标）；`nodeProvisionSupport` 签名改为接收调用方传入的 `managedCount`，不再读 `NodeOut.runtime_count/runtime_ids`（全量行含已注销/历史 → 「6/5/3」口径漂移根因）。
   - `src/views/RuntimeProvisionView.vue`：load() 并发增拉 `runtimesApi.listAll()`，`managedOf(node)` 改用 `activeManagedCount`；selected/boundSupport 同步。
2. **P3-2 错误列 error_message**
   - `src/views/RuntimeDetailView.vue`：最近操作错误列条件 `row.error_code || row.error_message`（两者独立可空），`[code, message].filter(Boolean).join(' ')`，补 `data-test="recent-op-error"`。
3. **manual_fallback 镜像对齐（逐字镜像 backend 45eb61d shared/protocols/provisioning.py::manual_fallback）**
   - `src/mocks/provisioningState.ts`：签名改 `(runtimeId, operationType, code, detail, opts?)`；code 空/纯空白 → NODE_PROVISION_UNSUPPORTED；reason = detail.trim().slice(0,300)，空回退 code；provision endpoint=/enrollment 且 command="" 刻意；deprovision endpoint=/deprovision 且命令由 `runtimeTeardownCommand` 内部同源派生（默认保留卷，删卷需显式卷名）；旧 Node 专门文案不拼 detail；runtimeId 空保留 `{runtime_id}` 模板占位。
   - `src/mocks/jobs.ts`：两处调用点适配新签名（deprovision 传 opts 不再传命令字符串）。
   - `src/mocks/handlers/provisioning.ts`：容量 409 details 携带结构化 `manual_fallback`（镜像 ensure_capacity）。
4. **人工出口渲染面板（P2-1）**
   - `src/views/OperationsView.vue`：失败/被拒终态 `result.manual_fallback` → ManualCommandPanel（test-id=op-fallback）。
   - `src/views/RuntimeProvisionView.vue`：受理前被拒（容量 409 等）从 `ApiError.details.manual_fallback` 渲染引导面板（test-id=provision-reject-fallback），独立于 op 时间线。
5. **证伪用例适配（前卡 WIP 的一部分，非重做）**：`tests/w4FixFe.test.ts` FULL_PERMS 类型化（Permission[]）、提示文案断言对齐实现「受管 Runtime N」、面板钩子对齐 op-fallback-*、R2 改 TOCTOU 时序（挂载时 2/3 放行 → 提交前服务端迁行 → 409，证伪更精准）。

## 四门禁（全部对最终修复树 4fb2555 实跑，日志见本目录）

| 门禁 | 结果 | 日志 |
| --- | --- | --- |
| vitest 全量 | **885/885 绿**（52 文件；基线 868 + 新增 17） | gate_vitest_full.txt |
| vue-tsc --noEmit | 0 错误 | gate_vue_tsc.txt |
| npm run build | ✓ built（含 vue-tsc 前置） | gate_build.txt |
| eslint . | **0 错误 / 8 警告**（基线持平，见下） | gate_eslint.txt |

eslint 8 警告归属核实：在基线 bb53b5c 隔离 worktree 对 ProfileEditorView.vue + RuntimeDetailView.vue 跑 eslint，同为 8 警告 0 错误 → 全部基线既存（multiline-html-element-content-newline），本卡未新增、按惯例不动。

## 红→绿数字（第一手复现，非引用前卡日志）

- **基线红**：detached worktree @ bb53b5c（.env/node_modules 软链主仓）跑 `tests/w4FixFe.test.ts + tests/provisioningF1.test.ts`：**16 红 / 20 绿（36）**。w4FixFe 17 例中 16 红 1 绿（S4 卷命令派生回归守卫基线即绿），provisioningF1 19 例全绿。与前卡 commit 口径「基线红 16/17」一致。日志：gate_vitest_baseline_red.txt。
- **修复绿**：修复树 4fb2555 同两文件定向跑：**36/36 绿**。日志：gate_vitest_fix_green.txt。
- 全量口径：868（前卡终态基数）+ 17（本批证伪）= 885，全绿。

## 前卡上报项（不修，留记录）

1. job-progress 命名路由缺失（既存缺口，前卡上报）。
2. mock GET /runtimes 默认含 revoked（前端已过滤兜底：activeManagedCount 显式 `status !== 'revoked'`，与后端 list_runtimes 默认排除 revoked 的口径对齐）。
3. R2 调试诊断字符串留测试断言（expect 第二参携带 toast/mismatch/hint/btn 诊断快照，无害，失败时助定位）。

## 纪律核对

- 未重做证伪用例（bb53b5c 的 17 例结构未动，仅前卡 WIP 内的适配随修复落盘）。
- 检查点 commit：修复 4fb2555 → 证据（本目录）。
- 未 push；main 未动（45ff144）；未改后端。
- 收尾用隔离 worktree：.worktrees/t_720d278a_base（基线红复现用，收尾后移除）。
