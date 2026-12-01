# 工程日志 — v1.3.4 FIX-FE-MINOR（t_33d987ed，frontend_dev）

## 任务与约束
- 卡：P3-1 风险级文案 / P3-2 卡片态回写标注 / P3-4 unresolved 拦截标注（v1.3.3 复测余 P3 显示语义项，人类裁决 A 清账）。
- lead 窄指令（11:03）：修复已提交 31b7d0d，本轮只①核实在库②复跑四门禁③补工程日志+截图④结卡；禁重做修复、禁扩大范围（P3-3 不在本卡）。
- 纪律：只 add 本卡路径；禁 push/禁改 main；worktree 独立（.worktrees/t_33d987ed）；宿主机临时进程用后即清。

## 时间线（UTC，2026-12-01）
- 09:45 attempt1 blocked：等后端 P3-1 契约（backend_dev 10:19 交付 42d6b6df，lead 10:20 解锁）。
- 10:21–10:46 attempt2：建 worktree/分支；契约探针；证伪基线 tests/v134FeMinorFix.test.ts 20 用例 19红/1绿，commit 5bd2eb3；基线全量 65 files 1167 绿实测。
- 10:46–11:01 修复实施（approvalInbox/wecomConnection/stateMachine/三视图/弹窗/mock 种子/契约重生成），lead 代提交 31b7d0d（attempt2 迭代预算耗尽）。
- 11:04–11:10 本轮（attempt3）：核实 31b7d0d 在库、工作区干净；契约 md5 四方对账（含后端分支真源 git show）；写 run_gates.sh 在最终提交树复跑全部门禁（不复用 10:xx 旧日志）：基线 detached worktree @5bd2eb3 定向 19红/1绿 + 全量 1167 绿；修复树定向 20/20、全量 66 files 1187/1187、vue-tsc 0 错、eslint 0 错 8 存量警告、build ✓ 13.30s；基线 worktree 用后即清。
- 11:10–11:18 浏览器取证：本卡 dev server 5299（5199 他卡占用不动）；登录→工作台/通道页 P3-1/P3-2 before/after→测试中心 P3-4 + simulate=fail 红色对照；9 张截图全部 vision 目检；期间修复视口截断（1600×1000 + scrollIntoView）与「待办」过滤隐藏已执行行（切全部状态）两处取证障碍。
- 11:18–11:20 清理 dev server（仅本卡 5299）；写 README/工程日志；证据包 commit。

## 关键决策
1. **证据与交付 SHA 绑定**：门禁在 31b7d0d 树复跑取新鲜日志，旧 scratch 日志仅作过程参考。
2. **证伪用独立 detached worktree**（t_33d987ed_base @5bd2eb3），跑完 remove，避免污染修复树；基线全量仍绿证明新增用例精准打中缺陷而非环境红。
3. **契约对账口径**：四方（FE 快照/FE docs/monorepo 根/后端 v1.3.4/be-minor-fix@33d0040）md5 42d6b6df 严格相等；后端 main 394b7223 为 v1.3.1 旧版不作基准。
4. **P3-1 fail-closed 镜像后端**：stored 无效按 pending 最高档回填、工具项缺风险级判 privileged、无 pending 且无效返回 ''（未评级）——绝不降级业务写；'' 不当 business_write 展示（后端卡语义）。
5. **P3-2 不臆造回帧**：只加「Console 已决策」info 标注 + 说明行，card_state=null 不展示；decided_via=null 历史数据按 Console 兼容推断。
6. **P3-4 对照取证**：mock 种子 failed 会被 computeTest 时间线重算翻绿（存量行为，不在本卡修），改用页面侧 testsApi.create(simulate:'fail') 造真实失败 run 证明红色「失败」语义保留。
7. **测试脏数据注入用类型强转**（BOGUS_RISK）而非放宽 MockChannelApproval.risk_level 联合类型。

## 踩坑与处理
- terminal background notify 参数两度报错 → 改前台长 timeout 跑门禁脚本。
- run_gates.sh 尾部 `tail -3` 在该 shell 环境报 invalid context（仅汇总输出失败，各分项 rc 已单独记录全 0）→ 日志数字用 grep 单独提取核对。
- 5199 端口 dev server 属他卡 t_1f199678（served 内容无本卡修复代码，初看误判缓存陈旧）→ 按纪律不动他卡进程，本卡另起 5299。
- 小视口截图表格/弹窗下半被截断（vision 目检发现 2 张废图）→ CDP 设 1600×1000 + 目标元素 scrollIntoView 重拍；废图覆盖/重命名，不留误导证据。
- 工作台默认「待办」过滤在重新导航后隐藏已执行行 → 状态筛选切「全部状态」再取证。
- mock 内存态整页重载即重置（会话掉登录同因）→ 取证链尽量单次调用内 SPA 完成；before 图利用重载重置种子重拍。
- EP filterable el-select：mousedown 不一定展开，wrapper.click() + input.focus() 稳定；选项在可见 popper 内按文本匹配点击。
- 测试中心 runtime 选项显示名是 finance-assistant-01/02（非 rt-fin-01/02 id）→ 按显示名选择。

## 安全
- 口令仅页面侧 import 读取用于表单填充，未落盘未回显；证据包凭据 0。
- .env 为符号链接共享主仓，全程未读内容入证据。
- 截图仅 mock 演示数据（zhang.san/li.si 等虚构用户），无真实凭据/参数值（弹窗本身防泄漏设计）。