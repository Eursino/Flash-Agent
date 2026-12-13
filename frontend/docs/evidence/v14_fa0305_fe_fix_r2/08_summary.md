# R2-MINOR 清除证据摘要 · ops.ts 遗留 422 注释/不可达分支

- 卡：`t_4adce462`（[v1.4.0][FA-03/05-FE 微修·R2-MINOR]）
- 分支 `v1.4/fa03-05-fe`，worktree `.worktrees/v14-fe`，基线 HEAD **3cadf63**（未 push、main 未动）
- 权威锚点：`/opt/data/projects/flash-agent/docs/code_review_report_fe_fa0305_r2.md`（approved=true，1 新 MINOR）

## 1) 改动（单文件，+3 / −2 = 5 行，≤5 行预算）

`src/mocks/handlers/ops.ts`（测试创建 handler）：

| 行 | 改前 | 改后 |
|---|---|---|
| :164-165（改后 :164-166） | `return fail(422, 'VALIDATION_ERROR', 'E2E/冒烟测试必须提供测试提示词')` | 新增 1 行注释说明后端不可达 + `return fail(400, 'VALIDATION_ERROR', …)` |
| :166（改后 :168） | 注释「枚举 **422** VALIDATION_ERROR / capability 409 …」 | 注释「枚举 **400** VALIDATION_ERROR / capability 409 …」 |

分支逻辑**未删除**：mock 侧仍保留「L4 必须提供测试提示词」的防御性校验（后端 `TestCreate.prompt` 有默认值且无空串规则，该分支后端不可达），仅把状态码口径由 422 对齐到实机 400，并消除与 7 行之下 `validateExecutionProfile` 枚举 400 分支自相矛盾的注释。

## 2) 后端口径取证（本卡未改后端，仅读取）

- `backend/flash-agent-backend/console/api/schemas.py:667`：`prompt: str = Field(default="请回复 pong", max_length=4000)` → 有默认值、无 `min_length`/空串规则 → 「缺 prompt」在校验层不可达
- `console/api/errors.py:151-161`：`@app.exception_handler(RequestValidationError)` → `status_code=400` / `VALIDATION_ERROR`（全局）
- 后端全仓 `grep -rEn "ApiError\(.*422"` → **0 命中**；权威契约 150 operation / **0 处 422** / 140 处 400（`POST /api/v1/runtimes/{runtime_id}/tests` 仅声明 `202`/`400`）

## 3) grep 复扫（证据 `01_before_grep.txt` / `07_after_grep.txt`）

| 扫描面 | before | after |
|---|---|---|
| 卡锚点区 `ops.ts:155-200`（测试创建 handler） | 2 处（:165 分支 422、:166 注释「枚举 422」） | **0 命中** |
| 本卡修复面其余文件 | — | `testContract.ts:50-51`、`tests/v14Fa0305Fe.test.ts:428` 为**合法引用**（裁决依据「150 operation 0 处声明 422」），`jobs.ts`/`db.ts`/`TestCenterView.vue`/`utils/testResult.ts` **0 命中** |
| 全仓其余 422 | 既有存量 | **未动**（见下） |

**遗留（非本卡范围，禁碰其他文件）**：`ops.ts:74,77`（操作 reason / Idempotency-Key 分支，**可达**分支，非「遗留注释/不可达分支」）与 `admin.ts`、`auth.ts`、`config.ts`、`confirmations.ts`、`device.ts`、`resources.ts` 等的 422 返回 —— 审查报告 INFO-1 已定性为既有存量并建议单开「mock 422 清理」卡，本卡按纪律未触碰（改动预算 ≤5 行、禁碰其他文件）。

## 4) 门禁（改动后工作区实跑）

| 门禁 | 命令 | 结果 | 证据 |
|---|---|---|---|
| 定向用例 | `npx vitest run tests/v14Fa0305Fe.test.ts --reporter=verbose` | **Tests 34 passed (34)** / rc=0 | `02_targeted_vitest.txt` |
| typecheck | `npm run typecheck` | rc=0（vue-tsc 无输出） | `03_typecheck.txt` |
| build | `npm run build` | rc=0（`✓ built in 12.28s`） | `04_build.txt` |
| 全量单测（安全网） | `npx vitest run` | **72 文件 / 1314 passed** / rc=0（与 R2 审查基数一致，零回归） | `05_vitest_full.txt` |
| eslint（改动文件） | `npx eslint src/mocks/handlers/ops.ts` | rc=0 / 无告警 | `06_eslint_ops.txt` |

## 5) 边界与纪律

- 仅改 `src/mocks/handlers/ops.ts`；未改后端、契约快照、生成类型、其他 mock handler、测试断言
- R1 六项修复 + 裁决 B（400）**未回退**：定向 34P 与全量 1314P 均与 R2 审查基数一致
- 只 add 本卡路径（源文件 + 本证据目录 + 工程日志）；未 push、main 未动
