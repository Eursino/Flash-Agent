# [v1.2][W2-9-FINISH] F1 前端精准收尾 — 工程日志（t_6d929e22）

日期：2026-11-27 · 分支：`v1.2/w2-9-provision-fe` · 主工作树：`frontend/flash-agent-frontend`
前卡 t_1aa9eac0 预算耗尽，本卡仅收尾测试+四门禁，**未重做**已提交的契约/API/纯逻辑/Mock/UI 视图。

## 落盘核实（范围 1）

前卡有 `src/mocks/provisioningState.ts` patch 失败警告。核实结果：
- `git status` 唯一 WIP 为 untracked `tests/provisioningF1.test.ts`，provisioningState.ts 磁盘内容 == HEAD（0d58d88），164 行完整。
- 全部导出在盘：nodeCapacity / managedRuntimeCount / ContainerStateFull / containerStateFor /
  GateFailure / nodeGateForProvision / nodeGateForDeprovision / forcePurgeGate / manualFallback / nodes 重导出。
- 消费方 import 逐一核对无缺失：handlers/provisioning.ts（containerStateFor/managedRuntimeCount/nodeCapacity/
  nodeGateForDeprovision/nodeGateForProvision）、handlers/resources.ts（containerStateFor）、jobs.ts（manualFallback）。
- 测试文件不直接 import provisioningState（经 handlers 间接覆盖），无需补齐导出。警告已在前卡落盘时消解。

## 提交链（基线 d88a5e9，未 push、main 未动、未改后端）

| commit | 内容 |
|---|---|
| 1ddfa15 | 前卡测试 WIP 落盘：tests/provisioningF1.test.ts（A 段契约证伪 7 例 §8.2/D8 + B 段 UI 接线证伪 B1-B4，共 11 例） |
| 3a4bb93 | 门禁修复①：tests/r4AppliedRecreate.test.ts OPERATION_TYPES 镜像断言 8→10（同步 F1 provision/deprovision） |
| 99f7a8d | 门禁修复②：RuntimeProvisionView.vue:70 TS2322 一行类型收窄（rt.node_id ?? ''） |
| （证据提交） | 本日志 + 四门禁新鲜日志 + 基线计数对账（哈希见 git log） |

## 修复明细（零业务行为变更）

1. **tests/r4AppliedRecreate.test.ts:76**（全量唯一失败）：旧断言期望 OPERATION_TYPES 为 F1 前 8 项。
   前端镜像 src/utils/stateMachine.ts 已含 provision/deprovision（4d9e83d 契约对齐）。
   **后端真源核实**：backend `.worktrees/t_67cac4db@a71e0dd`（v1.2/w2-6-deprovision）
   operation_service.py OPERATION_TYPES frozenset 含 provision/deprovision（W2-5/W2-6 注释明示 DB CHECK 迁移）；
   ALLOWED_OPERATION_PARAMS 6 键不变（该断言原样通过）。backend 主仓 32d42f4 尚未合入 F1（提交信息注明
   「F1 operation_type 合入时顺延 0017」），前端按 F1 契约分支对齐正确。故为旧测试断言过期，同步期望列表，不改镜像。
2. **src/views/RuntimeProvisionView.vue:70**（vue-tsc 唯一错误，build 同因失败）：
   `selectedNodeId.value = rt.node_id` — RuntimeInfo.node_id 为 `string | null`，selectedNodeId 为 `Ref<string>`。
   改 `rt.node_id ?? ''`。未绑定 Runtime 语义不变（null/'' 均不匹配任何 node.id，nodeMismatch/selectedNode 推导同值）。
   这是类型收尾，非 UI 重做（视图其余 376 行未动）。

## 四门禁（最终提交树 99f7a8d 复跑，新鲜证据）

| 门禁 | rc | 结果 | 日志 |
|---|---|---|---|
| vitest | 0 | **857/857（51 files）** = 基线 846 + 新增 11 | vitest_full.txt |
| vue-tsc --noEmit | 0 | 0 错 | vue-tsc.txt |
| npm run build | 0 | ✓ built in 12.93s | build.txt |
| eslint . | 0 | 0 err / **8 warn 与基线持平**（ProfileEditorView 4 + RuntimeDetailView 4，均为既有 multiline-html-element-content-newline） | eslint.txt |

基线对账：`vitest run --exclude tests/provisioningF1.test.ts` → **846/846（50 files）rc=0**
（vitest_baseline_count.txt），与 FIX-BUG001 证据（45ff144，846=843+3）一致；857-11=846 闭合。
新文件单跑：11/11 rc=0（vitest_f1_single.txt）。

## 纪律核对

- 禁重做：UI/Mock/基础层提交（4d9e83d→59f59c5→0d58d88→d88a5e9）零改写；本卡 diff 仅 2 测试文件 + 视图 1 行类型收窄。
- 检查点 commit：WIP 落盘 / 两处门禁修复各自独立提交。
- 未 push、main 未动、未改后端（后端真源仅读取核实）。
- 证据日志按仓库惯例 `.txt` 入库（.gitignore 排除 *.log）。

后续：lead 派 W2-10 前端审查。