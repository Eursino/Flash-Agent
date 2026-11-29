# ENGINEERING LOG — v1.2.1 TOKEN-UNITS-FE-FIX3（t_a27c4c9f）

- **卡片**：`[v1.2.1][TOKEN-UNITS-FE-FIX3]` 归一幂等微修（R3 MINOR-3 收尾，合入前最后一修）
- **分支**：`v1.2.1/token-units-fe-fix3`（从 `v1.2.1/token-units-fe-fix2` HEAD **d6a6bba** 新建独立 worktree `.worktrees/t_a27c4c9f`；未 push，main `8efd660` 未动）
- **审查输入**：`docs/code_review_report_v121_token_units_fe_r3.md`（t_5a4aecdb，approved=true，0 BLOCKER / 0 MAJOR / 1 MINOR-3 / 3 INFO）
- **后端参照**：`83b0db0`（独立只读 worktree，探针真函数实算，不采信自报）

## 1. 根因与修法（微卡，单点）

**MINOR-3**：`parseTokenLimitCore`（`src/utils/configSchema.ts`）只处理 boolean/number/string，
`bigint` 落入「非 string → rejectTokenValue」分支。对已含 BigInt（已归一）的 body 二次归一
（`validateConfigBody` 校验前再归一 / publish 归一前置）会多出 2 条后端不会产生的
「不是合法的 token 数」文案（判定一致，仅文案列表多 2 行）。

后端 `parse_token_limit`（providers.py:385）对 int **原样返回**
（`isinstance(value, int) → _bounded(value, value)`）——FE BigInt 即 Python int 镜像，必须同口径幂等。

**修法（1 行功能 + 2 行注释）**：`parseTokenLimitCore` 在 boolean 拒绝之后增加
`if (typeof value === 'bigint') return boundedTokenValue(value, value)` ——
镜像后端 int 分支；int64 量级守卫（`boundedTokenValue`）不变，fail-closed 不变，
Number 出口边界（≤MAX_SAFE→number，超出保留 BigInt）不变。

**同类闭合自查**（grep 全量调用点）：create_template(:488) / update_template(:567) /
create_version(:635) / update_version(:675) / publish(:823) 均经
`normalizeWriteBody → normalizeTokenUnits → parseTokenLimitBigInt → parseTokenLimitCore`；
validate(:731) 经 `validateConfigBody` 内部归一同核；UI 侧 `utils/validation.ts:148/172/210`、
`ProviderView.vue:310-311` 走 `parseTokenLimit`（Number 出口）同核。
**内核单点幂等 ⇒ 全路径幂等**，无逐调用点补丁，改动面未扩大。

## 2. 证伪（基线红 → 修复绿）

新增 `tests/tokenUnitsMinorFix3.test.ts`（19 例，全部用基线已有 API，基线可逐用例运行）：

| 侧 | 结果 | 证据 |
|---|---|---|
| 基线 d6a6bba（代码未动） | **9 failed / 10 passed (19)** | `01_baseline_RED.txt` |
| 修复后 | **19 passed (19)** | `02_fixed_GREEN.txt` |

9 红全为 MINOR-3 证伪：BigInt 再解析恒等（4 值）/ int64 溢出文案逐字 / Number 出口与 coerce int 路径 /
四态中两个 BigInt 态 n1≡n2≡n3 零错误 / partial=true 仅 2 条范围文案逐字同序 / partial=false 零单位文案 /
二次校验恒等 / e2e create+:validate 仅 2 条。10 绿为回归守卫（四态中 int/单位串/数字串态幂等、
错误路径幂等、非整数仍拒、publish/PATCH 幂等）——基线本就绿，修复后仍绿，证明未放宽判定。

**期望值锁定**：`11_be_probe_idempotent.py` 对真实后端 83b0db0 实算（`10_be_probe_idempotent.json`）：
- 五态 body（int-big/int-small/str-unit/str-digit/str-big）二次/三次归一 errors 恒 []、值稳定、入参不改；
- `validate_config_body(int body, partial=True)` 真函数（console.services.config_service 实 import）
  仅 2 条：`provider/context_window: 999999999999999999 is greater than the maximum of 1048576`、
  `provider/max_tokens: 111111111111111111 is greater than the maximum of 393216`（逐字注入测试）；
- `parse_token_limit(int64+1)` 溢出文案逐字注入测试；bool 拒绝文案同源；
- sha 锁定：STR_BIG/INT_BIG → **16b16c53…**、STR_UNIT/INT_SMALL → **90f444be…**、STR_DIGIT → **04576e70…**；
- publish 值未变判定（`inlined != body`）对 int body 为 False（不刷 sha）。

**mock↔BE sha 对拍**：e2e 用例经真实 configHandlers 落库 sha 与上述后端实算值逐字节一致
（create/:validate/publish/PATCH 四路径），fix2 的 12 例（含 90f444/16b16c/e8f60e 对拍）复跑 **12/12**（`03_fix2_regression.txt`）。

## 3. 门禁（修复后提交树复跑）

| 门禁 | 结果 | 证据 |
|---|---|---|
| vitest 全量 | **59 files / 1060 passed**（基线 58/1041 + 本卡 1/19），34.60s | `04_vitest_full.txt` |
| vue-tsc --noEmit | **exit 0（0 err）** | `05_vuetsc.txt` |
| eslint . | **0 errors / 8 warnings**（8 warn 全在未触碰的 RuntimeDetailView/ProfileEditorView，与基线一致） | `06_eslint.txt` |
| vite build | **exit 0**（✓ built in 12.81s） | `07_build.txt` |
| 三护栏（apiClient + channelContract + configPublishRefreshRefs） | **39 passed (39)** | `08_guardrails.txt` |

**契约保持**（`09_contract_md5.txt`）：`tests/contract-snapshot/openapi.json` md5 =
**ad6389f01102c6aff2325af87625f476**（未动）；`config_schema.py` md5 =
**978e6bfd8ebf0211880e9e04da56b364** == 后端 83b0db0 单源（未动）。

## 4. 纪律遵守

- 微卡禁扩大：功能改动 1 行（+2 行注释），仅 `src/utils/configSchema.ts`；测试新增 1 文件。
- 检查点 commit：代码+测试一提交，证据包一提交；只 add 本卡路径。
- 禁 push / 禁改 main：未 push，main `8efd660` 未动；后端参照 worktree 只读（git status 干净）。
- BigInt 用 `BigInt('...')` 构造（vitest esbuild 兼容，见 frontend-code-development 技能）。
- 凭据：worktree 的 .env/.env.production 仅软链接接入，内容未读取。
- 宿主机临时容器：本卡未起容器；后端对拍用既有 .venv 解释器 + 只读 worktree，用后 worktree 保留供审查复核（无残留进程）。

## 5. 变更文件

- `src/utils/configSchema.ts`（parseTokenLimitCore bigint 分支，+3 行）
- `tests/tokenUnitsMinorFix3.test.ts`（新增，19 例）
- `docs/evidence/v121_token_units_fe_fix3/`（本目录 12 文件）