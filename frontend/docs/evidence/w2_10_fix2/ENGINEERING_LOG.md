# 工程日志 — W2-10-FIX2：F1 前端失败出口 mock 终态时序修复（R2 唯一 MAJOR）

- 任务：t_35e55ae0 ｜ 分支：`v1.2/w2-9-provision-fe` ｜ 基线：e8c2154
- 提交链：e8c2154（基线）→ **c17daa6**（证伪用例，基线红）→ **03df8ed**（修复）→ 本证据包
- 判定输入：`docs/code_review_report_v12_f1_frontend_r2.md`（approved=false，0 BLOCKER / 1 MAJOR；R1 MAJOR-1/2/4 已闭环，本卡未重做）

## 1. 根因（三层叠加，均已实测确认）

失败人工出口在演示/验收路径 100% 不出现：

1. **mock 时间线**：`src/mocks/jobs.ts` 三条 Operation 时间线的终态步 `durationMs: 2000/2500`，
   使 `status` 先于 `finished_at`/`result` 到达 → 存在「status=failed 而 result=null」窗口。
2. **emit 条件**：`advanceOperation` 仅以 `before !== op.status` 决定 emit；真终态（result 落地）
   不再 emit，WS 消费侧收不到终态完整 result。
3. **停轮询早退**：`useJobWatch.refresh()` 见终态即 `stopPolling()`，窗口内的 result=null 被固化，
   `result_json.manual_fallback` 永不入 UI（R2 XHR 实测：末次轮询 status=failed/result=null）。

既有 C3 用例回拨 `created_at` 60s 直接跨过窗口，属假绿；本卡证伪用例坚持真实计时。

## 2. 修复（03df8ed，5 files，+74/-40）

1. `src/mocks/jobs.ts`：三条时间线终态步 `durationMs` 归零（镜像后端同事务写 status+result_json 的原子性）；
   `advanceOperation` 增 `wasFinished`，emit 条件扩展为「status 变化 OR finished 首次落地」，
   provision 分支提前 return 合并到统一出口。
2. `src/composables/useJobWatch.ts`：新增可选第 5 参 `resultReady?: (data) => boolean`；
   终态且 result 未就绪时经独立 `scheduleFinalFetch()` 有界补拉（`MAX_FINAL_FETCHES=3`，2s 间隔），
   就绪即停；未传第 5 参时行为与旧契约完全一致（既有「终态即停」断言不回归）。
3. 三 Operation 消费方接线 `(op) => op.result != null`：
   `RuntimeProvisionView.vue` / `JobProgressPanel.vue` / `OperationsView.vue`。
   TestCenterView / RunnerPolicyView（Test 通道）不接线，控制改动面。

## 3. 证伪 A/B（真实计时，禁 created_at 回拨）

新增 7 用例：`tests/provisioningF1.test.ts` D 段 4 例（D1 终态原子性 / D2 emit 覆盖 finished /
D3 端到端真实计时失败出口 / D4 succeeded result 完整）+ `tests/jobWatch.test.ts` 3 例
（未就绪有界补拉 / 始终未就绪预算耗尽 / 已就绪立即停）。

- **基线红**（e8c2154 + c17daa6 用例）：`5 failed | 27 passed (32)`，rc=1
  （红 = D1/D2/D3 + jobWatch 补拉 2 例；D4 与「就绪即停」为诚实护栏，基线即绿）。
  关键红断言：D3 `expected null to be truthy`（真实计时下人工出口不渲染）。
- **修复绿**（03df8ed）：同两文件 `32 passed (32)`，rc=0。
- 日志：`vitest_baseline_red.txt` / `vitest_fixed_green.txt`。

## 4. 四门禁（修复后全绿）

| 门禁 | 结果 | rc |
|---|---|---|
| vitest 全量 | **868 passed / 51 files**（基线 861，+7 新用例） | 0 |
| vue-tsc --noEmit | 0 错误 | 0 |
| npm run build | ✓ built in 12.73s | 0 |
| eslint . | **0 errors / 8 warnings**（与基线持平） | 0 |

回归子集（httpToolEditor/httpToolConfig/configVersionDelete×2/approvalInboxD8/provisioningF1）：
6 files / **76 passed**（基线 72 + D 段 4），rc=0。日志见 `vitest_regression_subset.txt`。

## 5. 真实浏览器探针（vite mock :5199，修复树 03df8ed）

登录走 UI 表单（口令仅填入掩码输入框，**未打印、未落盘、未入库**）；SPA 内导航避免整页重载重置 mock 会话。

- **失败路径**（`browser_probe_failure.json`，PASS）：提交 provision → 经 vite 模块图向 mock db
  注入 `params.simulate='fail'`（op-mwzkyerr5，注入时 op 龄 954ms，**未回拨 created_at**）→ 真实计时 ~7s 到 failed：
  - `provision-manual-fallback` 渲染 ✓；失败 alert ✓；状态文案「失败」✓
  - 引导文案含 endpoint `/api/v1/runtimes/rt-dev-02/enrollment` + 「人工部署命令」✓
  - 无空命令框、无复制按钮（provision command='' 刻意，MAJOR-3 渲染语义保持）✓
  - XHR/fetch 记录 5 次 GET：**failed_null_result=0**（基线 R2 观测到的 status=failed/result=null 帧消失），
    末次 GET status=failed、result 非空、manual_fallback.command="" ✓
- **成功路径**（`browser_probe_success.json`，PASS）：op-mwzkzbmub succeeded，
  result 完整（container_name=fa-runtime-rtdev02、volume_names×2、summary 非空），
  succeeded_null_result=0，`provision-success` 渲染 ✓。

## 6. 纪律声明

- 未重做 R1 MAJOR-1/2/4 已闭环项；未 push；frontend main 未动（45ff144）；未改后端。
- 检查点 commit：c17daa6（红用例）先于 03df8ed（修复），A/B 可复现。
- 证据不含凭据：探针 JSON 已扫描（password/token 0 命中）；截图未采集（避免令牌入镜）。
- 修复后由 lead 派 R3 聚焦复审。