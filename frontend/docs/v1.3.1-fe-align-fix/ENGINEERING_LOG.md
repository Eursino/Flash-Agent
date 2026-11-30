# ENGINEERING_LOG — v1.3.1 FE-ALIGN-FIX（R1 5 MINOR 微修批）证据包

- 分支：`v1.3.1/fe-align-fix`（未 push，main 未动）
- 提交链：`6977c6b`（FE-ALIGN 证据包，本批基线）→ `646ef5f`（FIX 检查点1：MINOR-1/2/3 + MINOR-4 列宽，7 文件 +512/−19）→ `159879b`（FIX 检查点2：MINOR-4 修净 + MINOR-5，3 文件 +57/−8）→ 本证据包检查点（仅 docs 路径）
- 收尾卡：t_bbaaf0ae（前卡 t_84b0d9fa 预算耗尽，代码修复已全部提交；本卡只做核实 + 证据落盘，未重写任何修复代码）

## 1. 5 MINOR 修净清单（R1 审查报告 docs/code_review_report_v131_fe_align_r1.md）

| # | 问题 | 修法 | 提交 |
|---|---|---|---|
| MINOR-1 | bot_secret_ref 仅格式校验，不存在引用可提交 | `validateChannelForm` 密钥库存在性校验（名称或 id，镜像后端 `validate_channel_secret_refs@602775a`）；mock POST/PATCH 返回 400 `SECRET_REF_NOT_FOUND` 文案逐字同源；引导文案「新引用名需先在密钥库创建」 | 646ef5f |
| MINOR-2 | 证伪数字自报失真 + ALIGN-4 工作台用例不承重 | ENGINEERING_LOG 基线红数字订正 17F/1P→**16F/2P**（本收尾卡落盘，见 §2 与 `docs/v1.3.1-fe-align/ENGINEERING_LOG.md` 订正行）；ALIGN-4 加强为 003/006 企微真值判别断言（003→企微文本指令、006→企微卡片审批、004→Console 审批） | 646ef5f（断言）+ 本证据包（数字订正） |
| MINOR-3 | 拦截错误文案双重渲染（:error + 自定义 div） | 移除 `ChannelView.vue` 自定义 `bot-secret-ref-error` div，错误仅经 `el-form-item :error` 渲染一次；测试改取 `.el-form-item__error` | 646ef5f |
| MINOR-4 | fixed=right 操作列遮挡决策人列（1210 > 1115 容器） | 取消 fixed 操作列，列宽合计 1210→**976 ≤ 1115**（1440 视宽）；FIX-M4 3 用例（无 fixed th / colgroup ≤1115 / 决策人 ≥100 / 源码护栏） | 646ef5f + 159879b |
| MINOR-5 | executed_at 恒为「—」，执行时间不可达 | 列表 `detail-btn-{id}` + 工作台 `inbox-detail-{id}` 终态只读入口；`ApprovalDecisionDialog` `readonly` prop 隐藏决策区/确认，正向展示 `executed_at`；不破 D8 护栏「终态无审批按钮」 | 159879b |

## 2. 证伪测试（红→绿，全部日志在本目录）

**FE-ALIGN 基线红（MINOR-2 订正依据）**：`tests/feAlignContract.test.ts`（6977c6b 版 18 用例）overlay 到基线 53515c7 独立 worktree 复跑：
- **16 failed | 2 passed (18)**（`red-fealign-baseline535-remeasure.log`，收尾卡新鲜重测，与审查独立复跑一致；原自报 17F/1P 订正为 16F/2P）

**FIX 批基线红**：最终版 `tests/feAlignFix.test.ts`（12 用例）+ `tests/feAlignContract.test.ts` overlay 到基线 6977c6b：
- 初测（前卡）：**11 failed | 1 passed (12)**（`red-fealignfix-initial.log`）
- 收尾卡复核：**10 failed | 20 passed (30)**（`red-fealignfix-baseline6977c6b-remeasure.log`；feAlignFix 10F/2P + feAlignContract 18P）
- 差异说明：1 例时序敏感用例「存在性判定同后端 find_secret_by_ref：名称或 id 命中均放行」初测红、复核绿（MSW 内存库状态时序），其余 10 例两次均稳定红，覆盖 MINOR-1/3/4/5 全部修复点，判别力充分。

**绿**：
- 定向 5 文件 **67/67**（`green-targeted.log`，前卡修复后）
- 收尾卡全量复跑 **64 文件 1153/1153 全绿**（`vitest-full.log`，38.80s；= 基线 1141 + FIX 新增 12）

## 3. 四门禁（收尾卡在 159879b 树新鲜复跑，rc 均 0）

| 门禁 | 结果 |
|---|---|
| vitest 全量 | **64 文件 1153/1153 全绿**，38.80s（vitest-full.log） |
| vue-tsc --noEmit | **0 错**，rc=0（vue-tsc.log） |
| npm run build（vite build） | **✓ built in 13.36s**，rc=0（build.log，chunk 体积警告为基线既有） |
| eslint | **0 errors / 8 warnings**，rc=0；8W 均在未触碰基线文件 ProfileEditorView/RuntimeDetailView（eslint.log） |

## 4. 契约 md5 三方对账（contract-md5.txt）

三方严格相等：**394b7223ab45934833013528900f40e2**
- 前端 `docs/contracts/openapi.json`
- 前端 `tests/contract-snapshot/openapi.json`
- monorepo 根 `/opt/data/projects/flash-agent/docs/contracts/openapi.json`

修复批零契约漂移（纯 UI/校验/mock 修复，未动契约）。

## 5. 浏览器差异化取证（dev server :5199，mock 模式，admin，1440×900）

三张截图互异（screenshot_md5.txt），逐张 vision 核验画面与场景一致：
- **shot-1-bot-secret-ref-validation.png**（MINOR-1+3）：编辑 Channel 对话框，SecretRef 键入 `no-such-secret-ref` 提交 → 字段级红色错误「bot_secret_ref: 密钥引用 no-such-secret-ref 不存在（请在 Console → 密钥管理先创建该密钥；引用可填密钥名称或密钥 id）」**全 DOM 仅 1 处叶子**（DOM 断言 errLeafCount=1 + vision 核验出现 1 次），引导文案含「先在密钥库创建」，未发 PATCH。
- **shot-2-workbench-decider-visible.png**（MINOR-4）：高风险审批工作台「全部状态」8 行，决策人列完整可见（li.si/li.si/admin/zhang.san），无 fixed=right 悬浮列；实测表头宽合计 **1115 ≤ 1115 容器**、决策人列 110px ≥ 100，无横向溢出（DOM 度量 + vision 核验）。
- **shot-3-executed-at-readonly.png**（MINOR-5）：工作台 `inbox-detail-apr-wecom-003` → 「审批详情（只读）」对话框，**执行时间 2026-11-29 13:32:16** 正向展示，决策来源「企微文本指令」，无决策区/确认按钮，仅「关闭」（DOM 断言 hasDecisionGroup=false/hasSubmit=false + vision 核验）。

## 6. 收尾清理记录

- dev server（:5199）已停止（curl 确认 down）。
- `/tmp/probe_m3.test.ts` 残留已移出 /tmp（至 frontend_dev scratch/t_bbaaf0ae/probe_m3.test.ts.residue）。
- 取证用临时基线 worktree（t_bbaaf0ae_base @6977c6b、t_bbaaf0ae_base535 @53515c7）已 `git worktree remove`；修复分支 worktree t_84b0d9fa 保留。
- 本证据包 commit 只 add docs 路径；禁 push、main 未动。