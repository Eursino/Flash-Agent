# [v1.3.1][FE-ALIGN] 工程日志 — 前端对齐契约 + bot_secret_ref UI

- 任务：t_02cb8669 ｜ 分支：`v1.3.1/fe-align`（基线 frontend main `53515c7`，独立 worktree，main 未动，未 push）
- 功能检查点 commit：**15174ef**（16 文件 +19149/−27，含契约真源/快照/生成物）
- 后端契约基线：main@`602775a`，md5 **394b7223ab45934833013528900f40e2**（113 paths）

## 1. 契约同步（FE≡BE 逐字节）
三方 md5 严格相等（见 contract-md5.txt）：
- FE 仓内真源 `docs/contracts/openapi.json` = 394b7223…
- FE 测试快照 `tests/contract-snapshot/openapi.json` = 394b7223…
- 项目级副本 `/opt/data/projects/flash-agent/docs/contracts/openapi.json` = 394b7223…

重生成：`npm run generate:api-types`（openapi-typescript 7.13.0，485.7ms）+ `npm run generate:contract`（**150 routes**）。
新增消费点：`/api/v1/runtimes/self/channel-decisions:audit` [post]（内部端点，openapi.d.ts:1390）；`ChannelApprovalOut.executed_at?: string | null`（:2512）；wecom settings `bot_secret_ref`（string/''/max_length 128/secret_reference/x-labels 机器人密钥引用）。
修复 `scripts/gen-contract.mjs`（existsSync import + 仓内契约源候选）与 package.json generate 源路径（worktree 可用）。

## 2. bot_secret_ref UI（方案乙配套）
`ChannelView.vue`：新增「机器人密钥引用（SecretRef）」el-select（filterable/allow-create/clearable，选项=Console 密钥库名称，值=引用名），与旧 `secret_env` **并列保留**（填 ref 优先，留空回落）。
引导文案（逐字）：「密钥存密钥库：选择已有密钥引用或输入新引用名（SecretRef），Runtime 注册/轮换时由 Console 动态注入，零容器操作；留空则回落 secret_env 环境变量（兼容旧配置）。」
安全：只存引用名，明文密钥永不展示/回显（SEC-004 提示保留）。字段级错误 `bot-secret-ref-error`（超长拦截「bot_secret_ref 过长」）。

## 3. 决策来源/执行时间真值（不再推断）
- `wecomConnection.ts` DECISION_VIA_LABELS +`console:'Console 审批'`；`ApprovalDecisionVia` 三值。
- 审批列表：来源列据 `decided_via` 真值；企微 userid（actor）行仅 wecom_card/wecom_command 渲染（Console 决策人走登录名列）。
- `executed_at` 展示：列表「决策人 / 时间」列第三行（`executed-at-${id}`，**不新增列**，守 FIX-1 11 列/1134≤1136px 预算）；决策框新增「执行时间」描述项（`decision-executed-at`，null→—）。
- mock 真值落库：approve 成功 → `decided_via='console'`；mark_executed 成功 → `executed_at=nowIso()`；种子 004 rejected/console、003/006 executed 带 executed_at。

## 4. 证伪测试（红→绿）
`tests/feAlignContract.test.ts` 18 用例（ALIGN-1..5：契约镜像/类型/通道 UI 旅程/来源与执行时间展示/配置旅程）。
- 基线 53515c7 红见证：**16 failed | 2 passed**（R1 MINOR-2 订正：原自报 17F/1P 不准确；审查独立复跑与收尾卡 t_bbaaf0ae 重测均为 16F/2P，见 `docs/v1.3.1-fe-align-fix/red-fealign-baseline535-remeasure.log`。第二条基线即绿用例为 ALIGN-4 工作台来源列——旧断言经 legacy `decisionViaLabel(null, decided_at)` 推断同样输出「Console 审批」而不承重，已在修复批 646ef5f 加强为 003/006 企微真值判别断言）
- 实现后：**18 passed (18)**
- 测试基建教训：EP 关闭下拉残留 DOM（jsdom popper 不展开），全局 querySelectorAll 串台 → 用 `input[aria-controls]→listbox` 精确归属；el-input data-test 落内层 input（inputOf 助手）。

## 5. 四门禁（日志在本目录）
| 门禁 | 结果 |
|---|---|
| vitest 全量 | **63 文件 1141/1141 全绿**（基线 1123 + 新增 18），40.51s（vitest-full.log） |
| vue-tsc --noEmit | **0 错**（vue-tsc.log） |
| npm run build | **✓ built in 13.49s**（build.log，chunk 体积警告为基线既有） |
| eslint | **0 errors**，8 warnings 均在未触碰基线文件 ProfileEditorView/RuntimeDetailView（eslint.log） |

## 6. 浏览器取证（dev server :5199，mock 模式，admin）
- shot-1：企微通道编辑框 — 机器人密钥引用选中 wecom-bot-secret + 引导文案 + secret_env 并列（vision 三项核验 ✓）
- shot-2：审批中心全状态历史 — executed-at-003/006 真实时间行；via-004=Console 审批、003=企微文本指令、005/006=企微卡片审批、pending=—（DOM 逐值核验 ✓）
- shot-3：007 决策框（决策前）— 来源/执行时间 null 安全显示 —
- shot-4：Console 同意 007 后 — 消息「审批通过，任务已执行（只执行一次）」；列表 status-007=已执行、via-007=Console 审批、executed-at-007=执行 2026-11-30 12:32:05（mock 真值落库→展示全链路 ✓）
- md5 见 screenshot_md5.txt；dev server 用后即清。

## 7. 纪律
检查点 commit ✓；只 add 本卡路径 ✓；禁 push ✓；main 未动 ✓；临时 dev server 已停 ✓。待 lead 审查合入。