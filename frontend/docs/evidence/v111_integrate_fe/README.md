# v1.1.1 INTEGRATE-FE 证据包（t_dd9adf08）

集成分支 `v1.1.1/integrate-fe`，基线 frontend main `25b96e8`，契约对齐后端 main `227ea8a`。
**本包所有日志均为集成 worktree（.worktrees/t_dd9adf08）亲跑原始输出；HEAD 来源见下。**

## 文件索引

| 文件 | 内容 |
|---|---|
| ENGINEERING_LOG.md | 合并拓扑 / 契约同步说明 / 门禁数字 / 纪律核对 |
| gate_vitest_full.txt | vitest 全量原始输出（45 files / 797 passed） |
| gate_vitest_full.json | vitest JSON reporter 逐文件结果（witness 核对用） |
| gate_vitest_full_json_run.txt | JSON reporter 运行控制台输出 |
| gate_vue_tsc.txt | vue-tsc --noEmit（exit 0） |
| gate_build.txt | vite build（exit 0，12.54s） |
| gate_eslint.txt | eslint .（0 errors / 8 warnings 基线既有） |
| baseline_eslint.txt | 基线 worktree d8-baseline @ 25b96e8 亲跑 eslint（同 8 warnings，对照用） |

## 提交序列与 HEAD 来源

main `25b96e8` → merge `90c76d4`(fix-fe@bfe2d8b) → `e8788b1`(fix-fe2@7a64cea)
→ `2289f56`(followup@6642c2f) → `d9acfb6`(fix-d9-fe@ffeb47c) → `b3e2ed8`(fix-d8@975d4cd)
→ `07ffaa0`(契约同步) → `058e674`(FE 镜像对齐) → 本证据包 commit（HEAD）。

契约三方 md5 相等：`79bbf766c2bc53dcf5299a856093ee00`
（FE tests/contract-snapshot/openapi.json = monorepo docs/contracts/openapi.json = 后端副本）。
