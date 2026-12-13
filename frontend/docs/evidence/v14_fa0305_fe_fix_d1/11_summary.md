# D1 微修交付摘要（t_27037f1b）

- 分支 `v1.4/fa03-05-fe`（worktree `.worktrees/v14-fe`），基线 `dab6bca`（未 push、main 未动）
- 实现提交 **`a652594`**（11 文件 **+91 / −52**）；证据提交见 `git log`（本目录随该提交入库）
- 权威锚点：`/opt/data/projects/flash-agent/docs/code_review_report_fe_fa0305_delta_d1.md`（approved=true，2 新 MINOR + INFO-1/2）

## 交付范围（4 项全部完成）

| # | 项 | 落地 |
|---|---|---|
| 1 | **MINOR-1 守卫用例** | `tests/v14Fa0305Fe.test.ts` MSW describe 内新增 **3 条**：`L4 缺 prompt → 400 VALIDATION_ERROR`（`createBody({ prompt: '' })`）、`操作 reason 空白 → 400`、`缺 Idempotency-Key → 400 IDEMPOTENCY_KEY_REQUIRED`；变异 3/3 变红（见 `09_mutation.txt`） |
| 2 | **MINOR-2 可达分支** | `ops.ts:74`（reason 空）/ `:77`（缺 Idempotency-Key）`fail(422→400)`，`code` 不变；后端 `routes/ops.py:146`、`:608` 实机 400 逐条核对 |
| 3 | **INFO-2 存量统一收敛** | 全仓 `fail(422` **32 处 → 0**（resources 20 / admin 5 / ops 2 / config 2 / device 1 / confirmations 1 / auth 1），逐处核对后端对应路由（`02_census_table.md`）；同步更新断言 2 处：`tests/runtimeTags.test.ts:150-161`、`tests/tokenUnitsGolden.test.ts:260-275` |
| 4 | **INFO-1 注释措辞** | `ops.ts` prompt 分支注释收敛为「**缺字段在后端不可达；空白串 mock 更严**（前端更严，不放行脏数据）」 |

## 关键数字

- **mock 422 清零**：`src/mocks/**` 422 命中 **0**；`src/**` `fail(422` **0**（`03_after_grep.txt`）
- **变异承重 3/3 CAUGHT**（提交树上执行，逐次还原）：
  - M-D1a `ops.ts:168`（prompt 分支）400→422 → `1 failed | 36 passed`，`expected 422 to be 400`
  - M-D1b `ops.ts:74`（reason）400→422 → `1 failed | 36 passed`
  - M-D1c `ops.ts:77`（Idempotency-Key）400→422 → `1 failed | 36 passed`
  - 三次还原后 `sha256=518a0790…` 与提交树一致（`RESTORED_IDENTICAL=True`），还原后定向复跑 **37 passed**
- **三门禁全绿**（最终提交树实跑）：
  - `npm run typecheck` rc=0
  - 全量 `npx vitest run`：**72 文件 / 1317 passed**（基线 1314，+3 新守卫，零回归）rc=0
  - `npm run build` rc=0（12.97s）
  - eslint：改动 11 文件 **0 problems**；全量 `npm run lint` **0 errors / 8 warnings**（全部基线既有 ProfileEditorView/RuntimeDetailView）
- **契约快照零 diff**：`tests/contract-snapshot` / `docs/contracts` / `src/api/generated` 均无改动；受管副本 MD5 恒 `724f75dd4151b79c39a462e064b8e5e0`
- **凭据扫描 0 命中**：敏感 needle（`VITE_DEMO_PASSWORD`）+ 5 类通用形态，22 文件 → `ENV_VALUE_HITS=0 / GENERIC_SECRET_HITS=0 / RESULT=ALL_CLEAN`（`10_credentials.txt`）

## 后端口径取证（只读，未改后端/契约）

- `console/api/errors.py:151-161`：`RequestValidationError` → **400 `VALIDATION_ERROR`**（全仓）
- 后端全仓 `ApiError(...422` = **0 命中**；`status_code=422` / `HTTPException(422)` = **0 命中**
- `openapi_contract.py`（MINOR-11）把每个 operation 的 `422` 整块改写为 `400`；权威契约 150 operation **0 处声明 422**
- → **无「真实 422 路由」需保留**，32 处全部收敛 400

## 遗留记录（如实登记，未越卡修改）

1. `admin.ts:110` `LAST_ADMIN`：后端**无**「不能停用最后一个系统管理员」规则（仅 `users.py:135-136` 的 409 `SELF_DISABLE_FORBIDDEN`），属 mock-only 更严规则，code 为 mock 专有。
2. `resources.ts:1999` `POST /secret-bindings`「Secret 不存在」：后端实为 **404 `SECRET_NOT_FOUND`**（`secret_service.py:259-263`），mock 归 400 `VALIDATION_ERROR`——既有近似，本卡只做 422→400 收敛，不改 code/行为。
3. `device.ts:53` mock 请求字段 `device_id` 与后端 `DeviceRotationRequest`（`device_type` / `device_credential`）不同名——既有近似。
4. `src/utils/skillDisplay.ts:57` 注释仍写「夹缝文本提交即 422」（生产 util 注释，非 mock；实机为 400）——超出本卡 mock 范围，留作后续卡。

## 合法 422 引用（逐条列明，均非 mock 返回码）

| 位置 | 性质 |
|---|---|
| `tests/contract-snapshot/openapi.json`（142 处） | 契约快照文本「不再声明 FastAPI 默认的 422」，本卡零 diff |
| `tests/channelWriteContract.test.ts:199` | 用例标题「…（pydantic 层实机口径，非 422）」 |
| `tests/v14Fa0305Fe.test.ts:429` | 裁决依据注释「权威契约 150 个 operation 0 处声明 422」 |
| `tests/v14Fa0305Fe.test.ts:540/541/550/561` | **本卡新增 3 条守卫用例**的「非 422 / 改回 422 须红」标注 |
| `tests/runtimeTags.test.ts:152` | 本卡同步后的断言注释「统一映射 400 VALIDATION_ERROR（非 422）」 |
| `tests/fixFe2SkillPaste.test.ts:9` | 文件头注释（既有） |
| `src/api/types.ts:904` | 注释「映射 400 …，非 422」（既有） |
| `src/utils/skillDisplay.ts:57` | 注释（既有，见遗留记录 4） |

## 产物

- 证据目录：`docs/evidence/v14_fa0305_fe_fix_d1/`
  `01_before_grep.txt` / `02_census_table.md` / `03_after_grep.txt` / `04_targeted_vitest.txt` / `05_vitest_full.txt` / `06_typecheck.txt` / `07_build.txt` / `08_eslint.txt` / `09_mutation.txt` / `10_credentials.txt` / `11_summary.md` / `12_diff_and_contract.txt`
- 工程日志：`docs/project_engineering_log.md`（同日新增条目）
