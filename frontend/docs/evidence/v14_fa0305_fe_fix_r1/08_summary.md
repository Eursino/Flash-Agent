# v1.4.0 FA-03/FA-05-FE · R1 修复证据包（t_9d5115da）

- 分支：`v1.4/fa03-05-fe`（复用 worktree `.worktrees/v14-fe`），基线 **5a0dbae**（未 push、main 未动）
- 权威报告：`/opt/data/projects/flash-agent/docs/code_review_report_fe_fa0305_r1.md`（0 BLOCKER / 2 MAJOR / 4 MINOR）
- 修复提交：**adefb2c**（MAJOR-1）→ **380df30**（MAJOR-2）→ **81daa76**（MINOR-1）→ **3eccdf1**（MINOR-2/3/4）→ **25b2dfe**（MINOR-2 枚举状态码按卡取 422）→ **b15597e**（证据包 + 工程日志）→ **裁决 t_80f111f9**（MINOR-2 枚举改回 **400** 实机口径，见下节与「裁决复跑」）
- 后端为唯一事实源；生产主逻辑（`TestCenterView` 三态/禁降级/五态语义、`utils/testResult.ts`）**未重写**，修复面仅 `src/mocks/*` + 1 处模板 + 种子 + 断言

## 逐项状态

| 项 | 修法 | 状态 | 证据 |
| --- | --- | --- | --- |
| MAJOR-1 mode 差异语义写反 | `mode_from_config` 仅在省略 mode 时追加；`tools_filtered`/`tools_from_config` 独立可并存；`mode.differs = requestedMode !== null && requestedMode !== effectiveMode`；`:382` 断言改为含两 tool flag 且不含 `mode_from_config` | ✅ | `09a_…_after.py` / `09b_diff_run.txt`（**CONSISTENT 4/4**）、`09_mock_vs_backend_differences_after.json` |
| MAJOR-2 非 L4/失败原因码伪造业务字段 | `finalizeTest` 仅 `isL4 \|\| isCase` 写业务字段（L1~L3 落库零业务字段）；`evaluateBusinessResult(ok, simulate)` 按 stop_reason 分派 `execution_incomplete` / `tool_execution_failed` / `technical_check_failed` | ✅ | `10_probe_level_fields_after.json`、`12_l1_shape_before_after.md` |
| MINOR-1 explicit 清空提示不可达 | 提示并入 explicit 分支（原 `v-else-if` 与 `v-if` 互斥 → 恒不可达）；新增 DOM 用例 | ✅ | `11_minor1_dom_mutation.txt`（还原模板 → 1 failed；修复后 34 passed） |
| MINOR-2 校验状态码/前置条件失真 | 非法枚举**前置**到 capability 门控之前，状态码取 **400 `VALIDATION_ERROR`**（裁决 t_80f111f9 选项 B · 实机口径）；`runtime_equivalent` 补「版本存在 + `status=='published'` + applied body 非空」 | ✅ | 回归用例 2 条 + `06_contract_guard.txt` + `13_ruling_rerun.txt` |
| MINOR-3 空 result 不投影 | `projectTestOut` 恒执行 `businessResultView`（空 result → `unknown/not_evaluated/unverified/[]`） | ✅ | 回归用例 1 条 |
| MINOR-4 无 fixture 种子 | `initDb()` 种 `test-seed-08`（`request.case_id='single_mcp_read'`，`model_source='fixture'`） | ✅ | 回归用例 1 条 + 既有分栏用例计数同步（模拟模型 2 条） |

### MINOR-2 状态码裁决（t_80f111f9 · 结论：**选 B · 实机口径 400**）

**结论**：mock 非法 `execution_profile` 枚举分支取 **400 `VALIDATION_ERROR`**（原 422 已改），依据为**实机口径**；
且核查后「契约口径 = 422」这一前提在本仓**并不成立** —— 契约本身已被重写为与实机一致（400）：

- **实机**：`console/api/errors.py:151-161`（`install_error_handlers(app)` 全局注册）把 `RequestValidationError`
  统一映射为 `400 VALIDATION_ERROR`；非法枚举在 `schemas.py:672` `Literal["runtime_equivalent","explicit"] | None`
  阶段即被拒 → 命中的正是该 handler。原 service 的 `400 INVALID_EXECUTION_PROFILE`（`test_service.py:72-76`）
  不可达，且它本身也是 400；后端全仓 `ApiError(..., 422)` **零命中**，不存在任何通往 422 的路径。
- **契约**：`console/api/openapi_contract.py`（MINOR-11）对导出物做**确定性重写**（每个 operation 的 `422`
  整块替换为 `400` + `ErrorEnvelope`）。实测受管快照 `docs/contracts/openapi.json` 与
  `tests/contract-snapshot/openapi.json`（MD5 均 `724f75dd4151b79c39a462e064b8e5e0`）：
  **150 个 operation 中 0 个声明 422**、140 个声明 `400 VALIDATION_ERROR`；
  `POST /api/v1/runtimes/{runtime_id}/tests` 仅声明 `202`/`400`，其 400 描述即
  「请求参数校验失败（实机返回 400 VALIDATION_ERROR；不再声明 FastAPI 默认的 422）」。
  → **报告该处「按 Pydantic 默认取 422」的建议有误**：本仓已显式消除 FastAPI 的 422 默认行为。
- **同仓先例**：`src/mocks/handlers/ops.ts:162-163` `timeout_seconds` 越界同为 `RequestValidationError` → 400；
  `src/api/types.ts:901-905` 亦注明「未知键由服务层映射 400 `PROVISION_PARAMS_INVALID`/`DEPROVISION_PARAMS_INVALID`，非 422」。

**为何不选 A**：MSW 镜像的目的是保真真实后端。mock 若返回实机永不可能出现的 422，等于让演示与前端分支按
一个不存在的行为编程（前端当前无任何 422 分支），并把「契约=422」这一已被本仓消除的历史缺陷重新引入。

**本卡遗留（超出本卡 2 文件边界，另行处理）**：`src/mocks/handlers/ops.ts:166-167` 的注释仍写作
「枚举 422 VALIDATION_ERROR」（代码路径已随之变为 400），属注释滞后；该文件不在本卡改动范围内，故只记录不改。
另 `ops.ts:164-165` 的「E2E/冒烟测试必须提供测试提示词 → 422」在后端无对应校验（`prompt` 有默认值且无必填规则），
亦属 mock 侧 422 家族的历史偏差，建议并入同一次 mock 422 清理卡。

`runtime_equivalent` 另保留一处**显式演示简化**（未镜像 `jobs.py:100-114` 的「所选 Profile 必须属于当前 applied body」）：
mock 的 Profile 资源（`prof-*`）与演示 applied body 内 `profile.profile_id`（`profile-applied`）不同源，
镜像后演示里任何显式选择都会被 409 拒掉；已在 `src/mocks/testContract.ts` 就地注明。

## 门禁（最终树实跑）

| 门禁 | 命令 | 结果 | 证据 |
| --- | --- | --- | --- |
| 类型 | `npm run typecheck`（vue-tsc --noEmit） | rc=0 | `01_typecheck.txt` |
| 测试 | `npm test`（vitest run） | **72 文件 / 1314 passed**（基线 72/1305，+9 例，零回归）rc=0 | `02_vitest_full.txt` |
| 构建 | `npm run build`（vue-tsc + vite build） | rc=0，12.67s | `03_build.txt` |
| Lint | `npm run lint`（eslint .） | rc=0，**0 errors / 8 warnings**（全部基线既有 ProfileEditorView/RuntimeDetailView） | `04_eslint.txt` |
| 组件测试 | `npx vitest run tests/v14Fa0305Fe.test.ts` | **34 passed** rc=0 | `05_component_test_v14Fa0305Fe.txt` |
| 差分（审查员脚本口径） | `python3 09a_mock_vs_backend_differences_after.py` | **CONSISTENT 4/4**（A/B/C/D mode.differs 与 flags 全一致） | `09b_diff_run.txt` |
| 契约护栏 | 受管 4 副本 MD5 + 快照零改动 | 4 副本均 `724f75dd4151b79c39a462e064b8e5e0`；`docs/contracts` / `tests/contract-snapshot` / `src/api/generated` 零 diff | `06_contract_guard.txt` |
| 凭据扫描 | 本卡改动文件 + 证据目录 + 工程日志 | 21 文件 / 3 个 .env / 8 个值 / **0 命中**（`RESULT=ALL_CLEAN`） | `07_credential_scan.txt` |

## 新增用例（+9，25 → 34）

1. `health/provider/mcp 终态：mock 不写业务字段…`（it.each ×3，MAJOR-2）
2. `失败原因码分派：超时 → execution_incomplete；工具失败 → tool_execution_failed`（MAJOR-2）
3. `R1-MINOR-1：已选 Profile → 切 explicit → 就地提示「已清空」且 form.profile_id 为空`（DOM，MINOR-1）
4. `非法 execution_profile 枚举 → 400 VALIDATION_ERROR`（MINOR-2；裁决 t_80f111f9 后取 400 实机口径）
5. `runtime_equivalent：已应用版本未发布 / 应用体为空 → 409 PROFILE_NOT_AVAILABLE_FOR_RUNTIME`（MINOR-2）
6. `result 为空的记录（排队中）→ 出参仍投影 unknown/not_evaluated/unverified/[]`（MINOR-3）
7. `演示种子含 case_id 预置用例 → 列表「模拟模型」分栏开箱可见`（MINOR-4）

（另有既有「预置用例分栏」用例的统计数字随种子同步更新：模拟模型 1 条 → 2 条、通过 1 → 2。）

## 边界与纪律

- 未改后端、未改契约快照/生成类型、未重写生产主逻辑；未 push、main 未动
- 差分脚本与探针的临时产物（`mockdiff.cjs` / `mockdiff_entry.ts` / `tests/_probe_r1_shape.test.ts`）用后即清，未入库
- `.env` 仅本地复用，值不入库不落日志（扫描只输出计数）

## 裁决复跑（t_80f111f9 · 选项 B · 实机口径）

| 复跑项 | 命令 | 结果 |
| --- | --- | --- |
| 类型 | `npm run typecheck` | rc=0 |
| 定向用例 | `npx vitest run tests/v14Fa0305Fe.test.ts` | **34 passed** rc=0 |
| 全量用例 | `npx vitest run` | **72 文件 / 1314 passed** rc=0（与裁决前同数，用例数不变，仅断言口径改 400） |
| Lint | `npm run lint` | rc=0，**0 errors / 8 warnings**（全部基线既有，与裁决前同数） |
| 构建 | `npm run build` | rc=0（12.6s） |
| 变异承重 | mock 枚举 `400 → 422`（脚本注入，跑后还原并校验） | **CAUGHT**：`Tests 1 failed \| 33 passed`，`AssertionError: expected 422 to be 400` → 还原后 34 passed |
| 契约护栏 | 受管 4 副本 MD5 + 422 声明计数 | 4 副本均 `724f75dd4151b79c39a462e064b8e5e0`；150 operation **0** 处声明 422；本卡未触碰契约/生成类型 |

实跑明细见 `13_ruling_rerun.txt`（含契约 4 副本 MD5、`errors.py:151-161` / `schemas.py:672` / `test_service.py:72-76` 原文、
后端 `ApiError(...422)` 零命中实测、本卡 2 文件 diff、门禁与变异输出）。
