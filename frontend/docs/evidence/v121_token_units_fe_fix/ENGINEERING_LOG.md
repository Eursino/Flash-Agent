# 工程日志 — [v1.2.1][TOKEN-UNITS-FE-FIX] mock 写入归一 + MINOR（t_0d08403f）

- **分支**：`v1.2.1/token-units-fe-fix`（独立 worktree `.worktrees/t_0d08403f`，从基线 `3c5d6c6` 新建）
- **提交链**：`3c5d6c6`（基线）→ `eb14805`（MAJOR-1 + MINOR-1/3/4 代码）→ `8a41ab4`（证伪/承重用例）→ 本证据包
- **main 未动**：`8efd6608a20293451f51250cf9f87a76f878a7f8`；未 push；未改后端；未改无关文件
- **审查输入**：`docs/code_review_report_v121_token_units_fe_r1.md`（t_4d4d2daf，approved=false，0B/1MAJOR/4MINOR/3INFO）

## 1. MAJOR-1（阻断）config mock 写入路径 token 单位归一

**问题**：`src/mocks/handlers/config.ts` 模板/版本写入未归一，落库保留 `"384K"`/`"1M"` 字符串，
`body_sha256` 按未归一口径（`049208…`），与真实后端「先 `normalize_token_units` 再 `canonical_json`」不同源。

**修复**（复用 `configSchema.normalizeTokenUnits` 归一内核，封装 `normalizeWriteBody` 单点调用，覆盖 **5 个写入点**，
逐字镜像后端 `console/services/config_service.py`）：

| mock 写入点 | 后端镜像锚点 | 处理 |
|---|---|---|
| create_template | :355 | body 先归一再落库 |
| update_template | :421 | 先归一再比对（避免 "384K" 与 393216 误判为变更） |
| create_version | :571 | 归一 → `canonicalJsonString` → `sha256Hex`，etag=body_sha256 |
| update_version | :701 | 同 create_version；If-Match 乐观锁口径不变 |
| publish | :835 | inline → normalize → validate → canonical/sha（顺序镜像后端） |

- 写入路径忽略归一错误（与后端 `body, _unit_errors = normalize_token_units(body)` 一致）；非法值由 `:validate`/保存前校验拦截，写入绝不抛错变 500。
- `sha256Hex`（`src/mocks/db.ts:69`，crypto.subtle 原始 hex）+ `canonicalJsonString`（sortDeep + JSON.stringify）
  ≡ 后端 `json.dumps(ensure_ascii=False, sort_keys=True, separators=(",",":"))` + `sha256` hexdigest。

**证伪（红→绿，真实 MSW 端到端，`tests/configMockWriteNormalize.test.ts`）**：
- 基线 `3c5d6c6` config.ts（无归一）→ **3 红**：create_template/create_version/update_version 落库 `'384K'`/`'262k'` 字符串（`06_major1_baseline_RED.txt`）。
- 修复 `eb14805` → **4 绿**：落库恒 int（384K→393216、1M→1048576、262k→268288），
  `body_sha256`/`etag` = `90f444bef944e0e63f91b57e5f19a9300dc2b6291f51c2fd33c2d44f632fc3dd`（`07_major1_fixed_GREEN.txt`）。

**mock↔真实后端逐字节对拍**（`13_probe_major1_body.py` / `14_probe_major1_output.txt`，后端 83b0db0 实算）：
- provider-only body `{"provider":{"base_url":"https://mock.local/v1","model":"mock-small","max_tokens":"384K","context_window":"1M"}}`
- 未归一 canonical sha = `049208026b2b3f21a812e0198bbac19583f9510a69fba181197098c17deaaadc`（MATCH_RAW，基线 mock 口径）
- 归一后 canonical sha = `90f444bef944e0e63f91b57e5f19a9300dc2b6291f51c2fd33c2d44f632fc3dd`（MATCH_NORM，真实后端口径）
- 测试三重承重：落库 sha == FE `canonicalJsonString(归一后 body)` 的 sha == BE 探针锁定值。

## 2. MINOR（4 项，按报告 §MINOR 逐条）

- **MINOR-1**：`tests/contract-snapshot/config_schema.py` 落后后端单源 → 直接同步后端 83b0db0 快照，
  md5 `47e2df88…` → **`978e6bfd8ebf0211880e9e04da56b364`**（与后端单源逐字节一致，`12_contract_md5.txt`）。
  消费方 `channelContract.test.ts`（MAX_CHANNELS=16）等护栏复跑全绿。
- **MINOR-2**：`ProviderView.buildInput` 客户端归一此前无 CI 承重（审查变异 m6 存活）→
  新增 `tests/providerBuildInputNormalize.test.ts`（真实 SFC 挂载 + setupState 驱动 buildInput()，3 用例）。
  **变异 m6 复验**：删 buildInput 两行 `parseTokenLimit` 赋值 → **3 红**（options 留字符串，`08_minor2_m6_mutation_RED.txt`）；
  还原 → 3 绿（`09_minor2_fixed_GREEN.txt`）。杀手成立。
- **MINOR-3**：`pyReprString` 不转义非可打印 Unicode → 新增 `NON_PRINTABLE_RE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}]/u`，
  对 `code !== 0x20 && NON_PRINTABLE_RE.test(ch)` 走 `\xNN`(<0x100)/`\uNNNN`(BMP)/`\UNNNNNNNN`(非 BMP)，
  镜像 Python `str.isprintable()` 否集。BE `repr` 18 例双向实证（`11_be_repr_groundtruth.txt`）+ 回归 8 例（`10_minor34_GREEN.txt`）。
- **MINOR-4**：空值无即时提示、保存文案为「'' 不是合法的 token 数」→ `validateContextWindow`/`validateMaxTokens`
  首行加 `typeof v === 'string' && !v.trim()` 分支返回「Context Window 不能为空」/「最大输出 Token 不能为空」；
  ProviderView 两 watcher 去掉 `v.trim() ? … : null` 静默兜底，空值也即时提示。`parseTokenLimit` 文案不变（golden 对拍依赖）。

## 3. 四门禁 + 三护栏（修复后提交树实测）

| 门禁 | 结果 | 日志 |
|---|---|---|
| vitest | **57 files / 1029 tests passed**（基线 1010 + 新增 19） | `01_vitest_1029.txt` |
| vue-tsc --noEmit | **0 errors** | `02_vuetsc_0err.txt` |
| vite build | **exit 0，✓ built in 14.54s**（chunk-size 警告为既有 element-plus 体积，非错误） | `04_build_exit0.txt` |
| eslint . | **0 errors / 8 warnings**（与基线一致） | `03_eslint_0err8warn.txt` |
| 三护栏（apiClient + channelContract + configPublishRefreshRefs） | **3 files / 39 tests passed** | `05_guardrails_39.txt` |

- **契约 md5 保持**：`tests/contract-snapshot/openapi.json` = `ad6389f01102c6aff2325af87625f476`（未动）。
- 新增 19 用例 = MAJOR-1 证伪 4 + MINOR-2 承重 3 + MINOR-3/4 回归 12。

## 4. 改动文件（8，全为本卡路径）

代码 5：`src/mocks/handlers/config.ts`、`src/utils/configSchema.ts`、`src/utils/validation.ts`、
`src/views/ProviderView.vue`、`tests/contract-snapshot/config_schema.py`。
测试 3：`tests/configMockWriteNormalize.test.ts`、`tests/providerBuildInputNormalize.test.ts`、`tests/tokenUnitsMinorFix.test.ts`。

## 5. 边界与决策

- **INFO-1**（BE 数值 repr ≥1e16 科学计数形态差异）不在本卡修：BE/FE 决策一致（接受/拒绝逐值相同），属已声明边界。
- 归一内核复用而非重写；五写入点单点封装避免逻辑漂移；publish 顺序逐字镜像后端。
- 环境：node v26.12.1 / vitest 4.1.12 / vue-tsc 3.x；BE python 3.13.5（`.venv`）。直调 `./node_modules/.bin/*`（慢网下 pnpm 重装超时）。
- 无长驻进程/服务器；无宿主机临时容器需清理。