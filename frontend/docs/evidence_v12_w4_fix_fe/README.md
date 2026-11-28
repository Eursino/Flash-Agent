# W4-FIX-FE 证据包（t_720d278a 收尾，分支 v1.2/w4-fix-fe）

- 基线 bb53b5c（证伪用例，前卡 t_b0733503）→ 修复 4fb2555（WIP 落盘）→ 证据 commit（哈希见 git log）。
- 红→绿：基线隔离 worktree 复现 **16 红/20 绿（36，w4FixFe 16红+1绿守卫 / provisioningF1 19绿）** → 修复树定向 **36/36 绿** → 全量 **885/885 绿**（868+17）。
- 四门禁：vitest 885/885、vue-tsc 0 错、build ✓、eslint 0 错 8 警（基线持平，bb53b5c worktree 复核同 8 警）。

| 文件 | 内容 |
| --- | --- |
| ENGINEERING_LOG.md | 工程日志（WIP 核实/门禁/红绿数字/前卡上报项留档） |
| gate_vitest_baseline_red.txt | 基线红复现 @ bb53b5c 隔离 worktree（16 failed / 20 passed） |
| gate_vitest_fix_green.txt | 修复树定向绿（36 passed） |
| gate_vitest_full.txt | 全量 vitest @ 4fb2555（885 passed / 52 files） |
| gate_vue_tsc.txt | vue-tsc --noEmit（0 错误） |
| gate_build.txt | npm run build（✓ built） |
| gate_eslint.txt | eslint .（0 errors / 8 warnings，基线既存） |

敏感值扫描：7 件全部 CLEAN（.env 口令类值字节串匹配，脚本 scan_ev_w4finish.py，仅打印 CLEAN/LEAK）。
