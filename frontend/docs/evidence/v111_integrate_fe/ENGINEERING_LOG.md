# v1.1.1 INTEGRATE-FE 工程日志（t_dd9adf08）

日期：2026-11-27 · 执行：frontend_dev · 分支：`v1.1.1/integrate-fe`（基线 frontend main `25b96e8`）

## 1. 任务与边界

合并五个已审前端分支到集成分支，契约同步对齐后端 main `227ea8a`，四门禁亲跑全 0。
**只准备集成分支：未 push 任何远端、未动 main、未改后端。** 全程在独立 worktree
`.worktrees/t_dd9adf08` 操作，主工作区（停在 v1.1.1/fix-fe @ bfe2d8b）与其它 worktree 不受影响。

## 2. 合并拓扑（--no-ff，逐分支可审计）

| 序 | merge commit | 源分支 @ tip | 内容 |
|---|---|---|---|
| 1 | `90c76d4` | v1.1.1/fix-fe @ bfe2d8b | D1 列表不展示 revoked + DELETE 软注销 |
| 2 | `e8788b1` | v1.1.1/fix-fe2 @ 7a64cea | D5 粘贴裁剪 + D6 复制回退 |
| 3 | `2289f56` | v1.1.1/fix-fe2-followup @ 6642c2f | D5 四 MINOR（基 7a64cea，顺序约束满足） |
| 4 | `d9acfb6` | v1.1.1/fix-d9-fe @ ffeb47c | D9 白名单留空允许所有提示 |
| 5 | `b3e2ed8` | v1.1.1/fix-d8 @ 975d4cd | D8 审批 UX 统一 inbox+决策框+反馈历史 |

五分支 tip 与卡内哈希逐一核对一致。**零手工冲突**：两处交叉文件由 ort 自动合并成功
（`tests/contract-snapshot/openapi.json` fix-fe×fix-d9；`src/api/generated/openapi.d.ts` fix-fe×fix-d8），
合并后 `git diff --diff-filter=U` 为空。视图层五分支零交叉。

## 3. 契约同步（对齐后端 main 227ea8a）

权威来源：monorepo `docs/contracts/openapi.json` ≡ 后端副本（md5 均 `79bbf766c2bc53dcf5299a856093ee00`）。

- `07ffaa0`：FE 快照整文件替换为权威副本（17432→17523 行；+105/-7，7 处「删除」全为描述文本被
  新版覆盖：D9 开放语义 ×6 + CM-003 D1 软删除说明 ×1，无破坏性删除）；
  `npm run generate:api-types`（openapi-typescript 7.13.0）重生成 `openapi.d.ts`（+8 行：
  D1 软删除注释、`decided_by_verified?: boolean | null`、`include_revoked?: boolean`）；
  `npm run generate:contract` 重生成 `contract-routes.ts`（145 routes，与合并态一致无 diff）。
  `config_schema.py` 快照与后端 `shared/protocols/config_schema.py` diff 为空，无需同步。
- `058e674`：FE 镜像 `src/utils/channelContract.ts` 对齐权威（快照升级后护栏 4 红的根因修复）：
  - wecom 补 `approvers`（string_list，default []，max_items 100，item_max_length 160）与
    `approval_ttl_seconds`（integer，default 900，60~86400，type/range_error 逐字），description 逐字镜像；
  - 新增 `validateApprovers` + `pyRepr`，逐字镜像后端 `_validate_approvers`（R1 MINOR-3/4：
    条目格式校验、空白条目丢弃、userid ∩ allowed_users 交叉校验、错误文案含 Python repr 风格）；
  - `allowed_users.description` 由 D9 卡 UI 化措辞同步为权威措辞（语义不变：留空=允许所有人）；
  - `src/api/types.ts` ChannelSettings 补两个可选字段（additive）；
  - `tests/channelWhitelistD9.test.ts` A① 两例断言改为权威语义标记（UI 层 B 组断言不动；
    权威描述以否定语境引用旧回执文案「不再回执『通道未配置允许用户』」，契约层零残留检查剔除该项）。
  - ChannelView 为 `hasKey()` 动态表单，新键无需 UI 改动（approvers 编辑 UI 属后端 F3 卡范围）；
    mock settings-schema 复用 `channelSettingsSchemaPayload`，自动同源。

同步后三方 md5 严格相等：FE 快照 = monorepo 权威 = 后端副本 = `79bbf766c2bc53dcf5299a856093ee00`。

## 4. 四门禁（集成态亲跑，全 0）

| 门禁 | 命令 | 结果 | 证据 |
|---|---|---|---|
| vitest 全量 | `npx vitest run` | **45 files / 797 tests 全过**（28.53s） | gate_vitest_full.txt / gate_vitest_full.json |
| 类型 | `npx vue-tsc --noEmit` | exit 0 | gate_vue_tsc.txt |
| 构建 | `npx vite build` | exit 0（12.54s；chunk>500kB 为既有信息性提示） | gate_build.txt |
| lint | `npx eslint .` | **0 errors** / 8 warnings（基线既有，见下） | gate_eslint.txt |

eslint 8 warnings 全部位于 `ProfileEditorView.vue` / `RuntimeDetailView.vue`
（vue/multiline-html-element-content-newline）。两文件与 main diff 为空；基线 worktree
（d8-baseline @ 25b96e8）亲跑 eslint 同为 8 warnings/0 errors（baseline_eslint.txt）——
既有噪音，按纪律不顺手改。vitest 日志中 jsdom XHR ECONNREFUSED 127.0.0.1:3000 为基线既有噪音，非失败。

### 五特性 witness（JSON reporter 逐文件核对）

- D1：runtimePurgeD1.test.ts 17/17
- D5：fixFe2SkillPaste 10/10 + fixFe2SkillLimits 2/2 + fixFe2Followup 15/15
- D6：fixFe2Clipboard 9/9
- D9：channelWhitelistD9 9/9
- D8：approvalInboxD8 11/11
- 契约护栏：channelContract 18/18 + configSchemaLocalExec 10/10
- 受影响既有套件：validation 60/60、r4AppliedRecreate 17/17、sec007AuditWorkbench 4/4

## 5. 提交序列（新→旧）

`<evidence>`（本证据包）→ `058e674`（镜像对齐）→ `07ffaa0`（契约同步）→ `b3e2ed8`（merge fix-d8）
→ `d9acfb6`（merge fix-d9-fe）→ `2289f56`（merge followup）→ `e8788b1`（merge fix-fe2）
→ `90c76d4`（merge fix-fe）→ `25b96e8`（main 基线）。

## 6. 纪律核对

- 检查点 commit：合并每分支一 commit、契约同步一 commit、镜像对齐一 commit、证据一 commit。
- 只 add 本卡路径（src/utils/channelContract.ts、src/api/types.ts、tests/channelWhitelistD9.test.ts、
  生成物、快照、docs/evidence/v111_integrate_fe/）；node_modules/.env 软链已写入 worktree info/exclude。
- 未 push（本地分支）、未改后端、未动 main。集成分支待 lead 核验后推送。
