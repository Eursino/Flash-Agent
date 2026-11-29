# 工程日志 · v1.2.1 TOKEN-UNITS-FE-FIX2（t_5743161e）

- **基线**：`v1.2.1/token-units-fe-fix` HEAD **9dfe7b9**（前卡 t_0d08403f 证据包提交）。
- **本卡分支**：`v1.2.1/token-units-fe-fix2`（从 9dfe7b9 新建，独立 worktree `.worktrees/t_5743161e`；未 push、main 8efd660 未动）。
- **R2 报告锚点**：`docs/code_review_report_v121_token_units_fe_r2.md` §5「🟢 MINOR-1（新）/ MINOR-2（新）」（approved=true，0 BLOCKER / 0 MAJOR / 2 MINOR）。
- **后端真源参照**：`/opt/data/projects/flash-agent/.worktrees/betu_fe_r1` @ **83b0db0**（只读）。

## 1. 两 MINOR 修复

### MINOR-1：publish 归一被 inlined 门控 → 归一前置（与 create/update 同源）

- **位置**：`src/mocks/handlers/config.ts` publish handler（原 :818-828 `if (inlineRes.inlined) { normalizeWriteBody… }`）。
- **后端真源**（`console/services/config_service.py:808-846`，逐行核对）：
  ```python
  body = json.loads(version.body_json)          # 落库原 body
  inlined = resolution.body                     # 内联后 body（无 profile 时 == body）
  inlined, _unit_errors = normalize_token_units(inlined)   # :833-834 无条件
  if inlined != body:                           # :836 与「落库原值」比较
      validate_config_body(inlined) → 400 CONFIG_INVALID
      version.body_json = canonical_json(inlined); version.body_sha256 = body_sha256(inlined)
  ```
- **修复**：`const normalizedInline = normalizeWriteBody(inlineRes.body)` **无条件执行**；
  `if (canonicalJsonString(normalizedInline) !== canonicalJsonString(v.body))` 才 recheck + 写回 + 刷新 sha/etag；值未变保留原 sha。
- **与 R2 建议字面式的偏差（有意，且被测试证明必要）**：R2 建议比较
  `normalizedInline !== inlineRes.body`；但 `inlineRes.body` 已含内联 manifest，正常内联场景
  （单位已是 int）归一前后相等 → 永不写回 → **manifest 丢失**。全量 vitest 实测：按建议字面式
  `tests/profileInline.test.ts` **3 用例红**（manifest undefined）；改为与 `v.body`（落库原值）
  比较后全绿 —— 这才是后端 `if inlined != body:` 的逐行同构（body=版本落库原值）。
- **证伪**（`15_baseline_red.txt` / `16_fixed_green_minor2.txt`）：
  - 存量字符串单位版本（seedLegacyBody 模拟边缘写入，sha=049208…）无内联发布：
    基线落库仍 `'384K'`/sha 049208…（红）→ 修复落库 `393216/1048576`、sha/etag=**90f444be…**（绿，BE 探针锁定值）。
  - 存量 18 位字符串版本发布：基线直接 200 发布（红）→ 修复 400 CONFIG_INVALID，
    错误文案携带精确 `111111111111111111 is greater than the maximum of`（绿），落库行未被污染。
  - 承重回归：int body 值未变发布 → 保留原 sha 90f444…（基线/修复同绿，镜像后端值相等跳过）。

### MINOR-2：18 位 >2^53 归一精度损失 → 归一内核 BigInt 全程

- **位置**：`src/utils/configSchema.ts` `normalizeTokenUnits`（原经 `parseTokenLimit` 的 Number 出口）。
- **修复**：改走 `parseTokenLimitBigInt`（BigInt 全程解析/换算）；输出边界
  `|v| ≤ 9007199254740991 (MAX_SAFE_INTEGER)` → `Number(v)`（无损往返，既有消费方/黄金对拍不变），
  超出 → **保留 BigInt**（中间态无损，即使随后被范围守卫拒绝）。
  BigInt 常量用 `BigInt('…')` 字符串构造（vitest/esbuild 兼容）。
- **配套同源改造**（BigInt 安全流经全链路，无 BigInt 时输出与 JSON.stringify 逐字节一致）：
  - `typeOkOne`/`walk`：integer/number 判定与 minimum/maximum 比较接受 bigint（原生精确比较）；
  - `pyRepr`：bigint → 精确十进制（错误文案不再出现舍入值）；
  - 新增导出 `jsonStringifyExact(value, space?)`：唯一标记 replacer + 序列化后还原精确整数字面量
    （镜像 Python `json.dumps` 对 int 的输出）；`canonicalJsonString` 改用它；
  - `src/mocks/helpers.ts`：`jsonResponse` 信封（镜像 msw HttpResponse.json，Content-Type/Content-Length 同源），
    ok/okPage/fail 切换 —— 否则响应遇 BigInt 抛 TypeError → 500；
  - `config-export`（config.ts）、`bodyReferences`（resources.ts）、`diffJson` 相等判定（diff.ts:142）、
    `formatDiffValue` 对象分支（diff.ts:220，DiffViewer added/removed 子树）→ jsonStringifyExact。
- **未改点核查**（确认 BigInt 不可达，避免微卡扩大）：
  - `modeCeilingIssues/Warnings`（validation.ts）只读 `body.runner.*`；归一只产 provider BigInt → 不可达；
  - `runnerPolicy.ts:307` 深克隆基准 = `buildEffective` = **仅已发布版本**；>2^53 必被 publish 范围守卫拒
    （validate 不过 → 409 VERSION_NOT_VALIDATED），发布体恒无 BigInt → 不可达；
  - `confirmationService.pyJson` 仅 provision/deprovision/purge intent（无配置 body）；
    `admin.ts:199` 仅审计事件 CSV（detail 无 body）；skills/jobEvents 为常量/ping → 均不可达。
- **证伪**（期望值全部由 `13_probe_minor2_bigint.py` 对真实后端 83b0db0 实算锁定，见 `14_probe_minor2_output.txt`）：
  - `'111111111111111111'` 归一：基线 Number **111111111111111100**（红）→ 修复 BigInt **111111111111111111n**（绿）；
  - MAX_SAFE 边界：`'9007199254740991'`→number 无损、`'9007199254740992'`→BigInt 精确（基线后者 typeof number 红）；
  - 范围守卫拒绝文案：基线 `111111111111111100 is greater…`（红）→ 修复精确 18 位（绿），且非类型错误；
  - canonicalJsonString/diffJson/formatDiffValue 遇 BigInt：基线 TypeError（红）→ 修复精确字面量/判 changed（绿）；
  - **端到端 sha 对拍**：create_version 18 位 body → 基线 sha **5559629e…**（Number 舍入口径，红）
    → 修复 sha **16b16c53…** == BE 探针 norm_sha（绿）；PATCH `'999999999999999999'`+`'1M'` →
    基线 abfaf5c7…（红）→ 修复 **e8f60e2e…** == BE 探针（绿）；mock DB 中间态保留精确 BigInt。
  - 响应 JSON 传输后客户端 JSON.parse 舍入与真实后端 JSON 被 FE 消费一致（非缺陷）；权威断言在 sha 与落库中间态。

## 2. 证伪汇总（基线 9dfe7b9 红 → 修复绿）

- 基线变体：`tests/tokenUnitsMinorFix2Baseline.test.ts`（临时 worktree `.worktrees/t5743_baseline` @ 9dfe7b9，
  仅剔除 jsonStringifyExact 单元用例 —— 基线无该导出，保留会整文件 import 失败；其余 11 用例全用基线已有 API）。
- **基线：10 failed | 1 passed (11)**（`15_baseline_red.txt`）—— 唯一绿 = 「int body 值未变保留原 sha」承重回归。
- **修复：12 passed (12)**（`16_fixed_green_minor2.txt`，含后补的 formatDiffValue 承重用例）。

## 3. 四门禁 + 三护栏（修复后最终树实测）

| 门禁 | 结果 | 证据 |
|---|---|---|
| vitest 全量 | **58 files / 1041 tests passed**（基线 1029 + 本卡 12） | `17_vitest_full.txt` |
| vue-tsc --noEmit | **exit 0（0 err）** | `18_vuetsc_0err.txt` |
| npm run build | **exit 0**（vue-tsc && vite build，✓ built in 12.84s） | `19_build_exit0.txt` |
| eslint . | **0 errors / 8 warnings**（8 warn 全在未触碰的 ProfileEditorView/RuntimeDetailView，与基线一致） | `20_eslint.txt` |
| 三护栏（apiClient + channelContract + configPublishRefreshRefs） | **39 passed (39)** | `21_guardrails_39.txt` |

- **契约保持**（`22_contract_md5.txt`）：`tests/contract-snapshot/openapi.json` md5 =
  **ad6389f01102c6aff2325af87625f476**（未动）；`config_schema.py` md5 =
  **978e6bfd8ebf0211880e9e04da56b364** == 后端 83b0db0 单源（未动）。
- **mock↔后端 sha 对拍**：384K/1M → 90f444be…（前卡探针沿用）；18 位 → 16b16c53…/e8f60e2e…（本卡探针），
  全部与真实后端 canonical_json+body_sha256 逐字节一致。

## 4. 纪律遵守

- 微卡范围：5 个源文件（+98/−20）+ 1 个测试文件 + 证据目录；未动 main、未 push、未改后端、未动契约快照。
- 只 add 本卡路径；检查点 commit（代码 → 证据包）。
- 临时基线 worktree `.worktrees/t5743_baseline` 证伪完成后即清理；无宿主机临时容器。
- 中途发现 R2 建议字面式会丢 manifest（profileInline 3 用例红），按后端真源修正比较对象后复跑全绿 —— 已记录于 §1。