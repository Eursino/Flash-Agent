# v1.4.0 FA-03/FA-05-FE 证据包（t_a208bcc7）

- 分支：`v1.4/fa03-05-fe`（独立 worktree `.worktrees/v14-fe`），基线前端 main **9c6c50a**（未动、未 push）
- 实现提交：**9e8aa4b**（8 文件 +1521/−23）；证据提交 = 本包与工程日志所在提交
- 后端权威基线：main **ffdd00f**（本卡不改后端）

## 门禁（最终树实跑）

| 门禁 | 命令 | 结果 | 证据 |
| --- | --- | --- | --- |
| 类型 | `npm run typecheck`（vue-tsc --noEmit） | rc=0 | `01_typecheck.txt` |
| 测试 | `npm test`（vitest run） | **72 文件 / 1305 passed**（基线 71/1280，+1 文件 +25 例）rc=0 | `02_vitest_full.txt` |
| 构建 | `npm run build`（vue-tsc + vite build） | rc=0，12.40s | `03_build.txt` |
| Lint | `npm run lint`（eslint .） | rc=0，**0 errors / 8 warnings**（全部为基线既有 ProfileEditorView/RuntimeDetailView multiline 告警；本卡新增告警已清零） | `04_eslint.txt` |
| 组件测试 | `npx vitest run tests/v14Fa0305Fe.test.ts` | **25 passed** rc=0 | `05_component_test_v14Fa0305Fe.txt` |
| 契约护栏 | 受管 4 副本 MD5 + 快照零改动 | 4 副本均 `724f75dd4151b79c39a462e064b8e5e0`；`docs/contracts` / `tests/contract-snapshot` / `src/api/generated` 零 diff | `06_contract_guard.txt` |
| 凭据扫描 | 本卡改动文件 + 证据目录 | 16 文件 / 8 个 .env 值 / **0 命中**（`RESULT=ALL_CLEAN`） | `07_credential_scan.txt` |

## 交付面与对应测试

1. **发起表单 execution_profile 三态**（`TestCenterView.vue`）
   - L4（agent_e2e / release_smoke）显示「按运行时配置复现（推荐）/ 显式指定 / 不指定（兼容旧行为）」；
     非 L4 显示「仅 L4 可用」说明且**不发送字段**（后端 400 `EXECUTION_PROFILE_REQUIRES_L4`）。
   - Runtime 未声明 `test_execution_profile` → 显式 error alert + 提交前拦截（**不静默降级**，后端 409 `RUNTIME_CAPABILITY_UNSUPPORTED`）。
   - explicit：Profile 选择禁用并自动清空（后端 400 `PROFILE_REQUIRES_RUNTIME_EQUIVALENT`）；零工具提示「本次仅测模型回复」。
   - 覆盖：DOM 3 例 + MSW 3 例（409 / 400 / 400）+ 纯函数 1 例。
2. **实际配置差异展示**：按 `execution_profile` 门控渲染实际 Profile 摘要 / 可见工具 / 有效预算 / 请求-实际差异表 + flags + 零工具标记；省略字段的旧记录**不渲染**该面板。
   - 覆盖：纯函数 3 例 + MSW 2 例 + DOM 2 例。
3. **业务结果展示**：`task_status`（success/partial/failed/pending_approval/unknown 中文语义+色彩）/`task_reason`/`evaluation_basis`/`missing_steps`，
   与 `technical_passed`、总体 `passed` 三者分标签；技术通过但业务未成功 → 醒目 alert；旧记录缺字段 → 「未评估」（不因非空回答/技术终止推断成功）。
   - 覆盖：纯函数 5 例 + DOM 2 例 + MSW 2 例。
4. **预置用例分栏**：`model_source=fixture` → 「模拟模型」，与真实模型、未标注三栏统计（当前页）+ 行内标签 + 详情标签。
   - 覆盖：纯函数 1 例 + DOM 1 例。
5. **TS 类型**：`TaskStatus` / `EvaluationBasis` / `TestBusinessResult` / `EffectiveBudget` / `DifferenceEntry` / `ExecutionDifferences` / `ProfileSummary`，`TestResult extends TestBusinessResult`。
6. **MSW 镜像**：`src/mocks/testContract.ts`（校验 + `business_result_view` 按键存在语义投影 + execution-profile 结果形状）、`handlers/ops.ts`（list/get 投影 + 创建校验）、`jobs.ts`（终态业务字段与差异字段）、`db.ts`（rt-fin-01/02、rt-sup-01 声明能力，rt-dev-01 等保持不支持以作对照）。

## 边界与纪律

- 未改后端、未改契约快照/生成类型；未触碰桌面端/会话页/事件流 UI/`RunnerPolicyView`。
- 本卡不含完整浏览器旅程自验（组件级渲染断言）；宿主机项目容器 0，真实模型/企微/ERP 连接 0。
- 仅 add 本卡路径；未 push、main 未动。
