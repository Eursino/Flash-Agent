# 工程日志 — v1.3 FE-RETIRE-DELETE-CONT2（t_83caba31）

日期：2026-11-29。分支 `v1.3/retire-delete-fe`，worktree `.worktrees/t_37998528`。
续做卡：前卡 t_9a920394 预算耗尽，~70% 已落盘（6023491→2303c15）。本卡从 2303c15 零重做收尾。

## 1. 恢复锚点核实

- worktree `.worktrees/t_37998528` 存活，HEAD=2303c15，与卡文一致。
- 已入库成果（B4 人性化+承重、mock retire 端点/守卫同源/CANARY_HISTORY 废除/FK SET NULL、
  视图退役函数+helpers、v13 import 修复、cvd/def017 承重）全部保留，未重做。

## 2. 契约同步 9ac54d25（务必项）

- 源：后端 `v1.3/retire-delete-fix@bd6bc94`（worktree t_87e06ba9）docs/contracts/openapi.json。
- 逐字节 cp 到 FE `tests/contract-snapshot/openapi.json`，md5=**9ac54d25cb1dde8aaa26be6beb2fe98d**。
- 三方对账一致：FE 快照 ≡ 后端 bd6bc94 源 ≡ monorepo 根 docs/contracts/openapi.json。
- 重生成 `openapi.d.ts`（openapi-typescript 7.13.0）；`contract-routes.ts` 重生成**零 diff**（149 routes），
  实证 retire 结构不变、仅 description/guidance 文案变。
- `config_schema.py` FE 快照 ≡ BE 单源 md5=ab7a87fec6ec1104720eb653a9be827d（diff 空，无需改）。

## 3. 视图接线（剩余清单 1）

ConfigPublishView.vue：
- **A 退役入口**：版本行「退役」按钮（data-test=version-retire）接已入库 retireVersion；
  published/applying/applied/failed/rolled_back 可退役，draft/validated/retired 置灰。
  受保护 409 VERSION_RETIRE_PROTECTED → el-dialog（version-retire-protected-message）
  如实展示 blockers 三列表 + guidance（弃 ElMessageBox.alert，避免不可达）。
- **A2 模板删除置灰**：被版本引用 → 删除按钮 disabled + el-tooltip 包 span 展示
  templateDeleteProtectedHint（与后端 409 TEMPLATE_IN_USE 口径同源）；删尽版本后可删。
- 操作列宽 320→380 容纳新按钮。

## 4. B1/B2/B3（剩余清单 2-4）

- **B1**：submitPublish privileged catch 内**先复位 publishing=false** → 悬挂 MessageBox 二次确认
  （用户未操作期间主「确认发布」按钮可用，不 loading）→ 确认后 publishing=true → ack 重发 → finally 复位。
  证伪用例：悬挂 promise 期间断言主按钮非 loading。ack 成功回归只断言 is-loading=false
  （成功后 disabled 来自基线既有 `!!publishResult` 防重发守卫，2303c15:1262 已入库，非 B1 锁死，属预期）。
- **B2**：canaryPilotDone computed = `phase==='pilot' && member_count>0 && applied_count>=member_count`；
  命中 → el-alert（canary-pilot-done）「试点已完成，可推进」，**保留人工推进**（不自动 advance）。
- **B3**：发布成功文案改消费后端 `affected_summary`（publishSuccessText），不再前端自己数 ids。
  灰度场景展示「待灰度批次下发（不是未生效，是等灰度推进）」，与后端 publish_delivery 逐字同源。

## 5. mock publish 四字段 + types + cvd import + v13 断言（剩余清单 5）

- mock `mockPublishDelivery(targets)` 镜像后端 config_service.py:929 publish_delivery 逐台判定：
  `members &= targets`、allowed=pilot+非 running 批次、跳过 MOCK_CANARY_TERMINAL_STATUSES、
  direct/canary/混合/无目标四分支文案同源。publish 出参 spread 四字段
  （distribution_mode/affected_summary/confirmed_runtime_count/pending_runtime_count）。
- types.ts `PublishResult` 由 `S['PublishOut']` 派生（:653），生成物已含四字段，**无需手补**。
- cvd configApi import 修复（tests/configVersionDelete.test.ts:18 增 import，LSP 红消解）。
- v13 断言修正：B4 改用真实 API `validateConfigBody`（来自 configSchema.ts:916，返回 {valid,errors:string[]}，
  错误串带路径前缀 `provider/max_tokens: `）；validateMaxTokens(400000) 文案
  「最大输出 Token 必须在 1~384K（393216）」；WIRE B3 fixture 补 members。

## 6. golden 承重同步（全量门禁发现的基线既有红）

全量首跑 13 红，集中在 configSchemaValidation/tokenUnitsGolden/tokenUnitsMinorFix3。
归因：`git diff 2303c15 -- src/utils/ 三测试文件` **零 diff** → 本卡未动这些代码，
红是前卡 B4 人性化（中文双写）入库后遗留的 stale golden 期望（英文边界文案），属基线既有。
修复（承重同步，非改判定）：
- 写 be_golden_probe4.py 对**真实后端 bd6bc94** 再生 golden（输入集与 v3 逐字一致，48/31/9/5）。
- 新旧 golden 逐节对拍：parse/normalize/defaults **零差异**，validate_partial **恰 7 处**越界文案
  英文→中文双写（「低于下限 1K（1024）」「超过上限 384K（393216）」等），与后端 iter_schema_errors 同源。
- 替换 fixture + 同步三测试期望文案 + golden 锚点 83b0db0→bd6bc94。
- 复跑三套件 184/184 绿。

## 7. 探针清理 + symlink 核查（剩余清单 6）

- 删除 tests/v13B1Probe.test.ts、v13B1Probe2.test.ts（正式用例已覆盖，探针不入库）。
- **docs/contracts symlink 核查**：主仓 `docs/contracts` 是指向 monorepo 根 docs/contracts 的符号链接，
  `git ls-files docs/contracts`=0（**未跟踪、未入库，无污染**）。它是 gen-contract.mjs 与 channelContract
  护栏从嵌套 worktree 解析契约的实际读取路径，删除会断链 → **保留**，仅核实在案。worktree 内无独立 symlink。

## 8. 证伪（基线红 → 修复绿）

- 基线 2303c15 临时 detached worktree（软链主仓 node_modules/.env），注入本卡新测试 → **8 红**：
  WIRE B3×2、VIEW A1 退役入口、A1 受保护对话框、A2 模板删除置灰、B1 悬挂、B2 试点提示、B3 文案消费。
- 修复后同套件 **54/54 绿**。基线 worktree 已 `git worktree remove --force` 清理。

## 9. 门禁终态（最终提交树实跑）

- vitest 全量：**60 files / 1080 tests 全绿**（基线 1060+）。
- vue-tsc：**0 error**（修 v13 groups.list mock 补 description 字段后）。
- build：✓ built in 13.99s。
- eslint：**0 error / 8 warning**（全在 ProfileEditorView/RuntimeDetailView，基线既有，非本卡文件）。
- 三护栏：apiClient + channelContract + configPublishRefreshRefs **39/39**。
- 契约 md5 9ac54d25 FE≡BE≡monorepo 根。

## 10. 提交链

2303c15（前卡检查点）→ **ff6ddaa**（本卡代码：视图接线+B1/B2/B3+契约同步+golden 承重）→ 证据提交（哈希见 git log）。
只 add 本卡路径；未 push；main 未动。宿主机无遗留临时容器/worktree。
