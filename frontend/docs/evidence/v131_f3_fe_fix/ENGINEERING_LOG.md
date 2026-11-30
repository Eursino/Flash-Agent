# 工程日志 — [v1.3.1][F3-P1-FE-FIX] 修复审查 4 MINOR（t_917f0edb）

- 分支：`v1.3.1/f3-card-fe-fix`（从 `v1.3.1/f3-card-fe` HEAD **97a703d** 新建，独立 worktree `.worktrees/t_917f0edb`）
- 审查真源：`docs/code_review_report_v131_f3_card_fe_r1.md`（t_96470cb5，approved=true，0B/0MAJOR/4MINOR/4INFO）
- 功能 commit：**7e08520**（9 files，+432/−77）；证据包 commit：本检查点（见 git log）
- main 未动；未 push；只 add 本卡路径。

## 修复点（4 MINOR 逐项）

### MINOR-1 表格横向溢出截断时效列
- 根因：11 列宽合计 **1540px** > 1440 视口容器 **1136px**（溢出 404px），且操作列 `fixed="right"` 悬浮遮挡「卡片时效」列；提交时间/决策人列被推出视口。
- 修法（`src/views/ChannelApprovalsView.vue`）：
  1. 取消操作列 fixed（悬浮覆盖是截断根因），改普通列；
  2. 11 列全部改 min-width 紧凑布局：120/90/104/120/90/110/92/**128(卡片时效)**/100/104/76 = **1134px ≤ 1136px**；
  3. 时间戳拆两行（`formatTimeSplit` + `.time-split{white-space:pre-line}`），压缩时间列宽；
  4. `.ttl-window{word-break:keep-all}` 保证「约 15 分钟内有效」整词换行不拆字；
  5. 窄视口（<1134 容器）由 el-table 原生横滚承接，时效/提交时间列在 1280 视口仍完整可见（列区间 726–954px < 961px 容器）。
- 证伪：基线浏览器实测 scrollWidth=1540/fixedRight=1（b01 截图视觉核验遮挡）→ 修复 scrollWidth=1136=容器、fixedRight=0、时效列完整可读（01/02 截图 + vision 逐字核验无省略号）。

### MINOR-2 mock 状态 token 越界（disconnected）
- 后端真源核对：`runtime/channels/manager.py:64-72` 仅 8 个 STATUS_*（disabled/idle/connecting/connected/reconnecting/credential_missing/error/kicked），:93 默认 idle；全后端 grep `disconnected` 0 命中。
- 修法：`src/mocks/db.ts` offline 种子 `disconnected`→**`reconnecting`**（配 last_error「长连接已断开，等待重连」语义）；兜底快照→**`idle`**（镜像 STATUS_IDLE 默认）；`src/api/types.ts:414` 注释镜像 8 token；`tests/wecomCardP1.test.ts` 3 处 token 同步。
- 证伪：基线通道页连接标签裸显 `disconnected`（b05）→ 修复显示「重连中」（05）；vitest 断言 mock 全量 status ∈ BE 8 token 集合（基线红）。

### MINOR-3 pending 来源标签空态语义
- 根因双层：① mock 007 pending 预写 `decided_via/decided_actor`（BE `wecom.py:2102/2126` 四眼分支 return 早于 :2182 record_decision_source，pending 单不应有来源）；② `decisionViaLabel(via)` 对空 via 一律回「Console 审批」，未决策单误标。
- 修法：db.ts 007 来源归 null；`decisionViaLabel(via, decidedAt?)` 单点门控——未决策（decided_at 空）→「—」，已决策且空 via→「Console 审批」；三处消费面（ChannelApprovalsView / ApprovalWorkbenchView:289 / ApprovalDecisionDialog:235）统一传 decided_at。
- 证伪：基线 pending 001/002=「Console 审批」、007=「企微卡片审批」（b02）→ 修复三处全「—」（03 列表 + 06 对话框）；已决策行来源不变（003 文本指令/005/006 卡片审批/004 Console）。

### MINOR-4 /channels/:id/status 重复请求
- 根因：页面与 WecomConnectionBanner 各持一个 `useWecomConnection` 实例，挂载/刷新各请求一次 → 每次 2 请求。
- 修法：Banner 降为纯展示组件（props 下发 + emit refresh + defineExpose），页面唯一 composable 实例；刷新按钮与 Banner @refresh 同源走 `conn.refresh()`，删除 bannerRef 联动双消费。
- 证伪（线级计数，非 spy）：vitest MSW server.events 基线挂载 2→修复 1；浏览器 performance resource entries 基线在线/离线挂载均 **2**（b04）→ 修复在线/离线挂载均 **1**、每次刷新 +1（04）。

## 门禁（全绿）
| 门禁 | 结果 | 日志 |
|---|---|---|
| 基线证伪（97a703d detached 树跑新测试） | **8/8 红**（四类缺陷逐条复现） | 00_baseline_falsification.txt |
| vitest 全量 | **62 files / 1123 tests 全绿**（基线 61/1115 + 新增 f3CardFeFix 8 用例） | 01_vitest_full.txt |
| vue-tsc --noEmit | rc=0 | 02_vue_tsc.txt |
| vite build | rc=0（✓ built in 13.19s） | 03_build.txt |
| eslint . | rc=0，0 errors / 8 warnings（均在 ProfileEditorView/RuntimeDetailView，非本卡文件，与基线同） | 04_eslint.txt |
| 契约 md5 三方 | **69798ce300af010d79151a426721ba30**（FE 快照 = monorepo 根 = BE v1.3.1/f3-card-fix 真源），零改动无需重导 | 05_contract_md5.txt |
| 浏览器差异化截图 | 修复 6 张 + 基线 4 张，vision 逐张核验 | shots/ + 06_browser_differential.json |
| 凭据真实值 | 0（取证用 REVIEW-ONLY mock 会话种子，临时注入取证后 git checkout 还原未提交；未输入任何真实口令） | grep 核验见下 |

## 取证环境备注
- 宿主机 inotify watch 耗尽（ENOSPC）→ vite dev 以 CHOKIDAR_USEPOLLING=true 启动（:5199 修复 / :5198 基线），取证后两进程已 kill。
- 基线对照 worktree `.worktrees/t_917f0edb_base`（detached @97a703d）取证后已 `git worktree remove --force` 清理。
- 截图工具默认 full-page 捕获在隐藏 tab 超时 → 改 Page.bringToFront + viewport-only CDP 捕获，每张立即落盘唯一文件名。
- 1280 视口 001 行时效「约 12 分钟内有效」为 keep-all 换行（非省略号截断），region 放大逐字核验；二行位于视口下沿，滚动后重拍 02 完整呈现。

## 纪律自查
- 检查点 commit：7e08520（功能+测试）→ 本证据包 commit；只 add 本卡路径（src 9 文件 + docs/evidence/v131_f3_fe_fix/）。
- 禁 push ✓（无 push 操作）；禁改 main ✓（main 仍在 lead worktree 8c3bc32，未触碰）。
- 临时资源用后即清 ✓（dev server ×2 killed、基线 worktree removed、REVIEW-ONLY 种子 reverted）。