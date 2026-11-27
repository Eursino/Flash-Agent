# v1.1.1 FIX-D9-FE 证据包（t_606b3823）

通道用户白名单「留空=允许所有人；添加用户=仅白名单内用户可访问」（人类裁决 2026-11-27，
覆盖 AUD-004/§6.4 fail-closed 默认）。分支 `v1.1.1/fix-d9-fe`，基线 25b96e8，
修复提交 cf39e48（未 push）。详见 [ENGINEERING_LOG.md](./ENGINEERING_LOG.md)。

## 快速数字

- 证伪 A/B：基线 25b96e8 隔离 worktree **6 failed | 3 passed** → 修复提交 **9/9 passed**
- vitest 全量：基线 **724/724**（38 文件）→ 修复 **733/733**（39 文件，+9）
- build（vue-tsc --noEmit && vite build）：**rc=0**（vue-tsc 0 错误，vite 1828 modules / 18.23s）
- eslint：**rc=0，0 errors** / 8 warnings（基线既有、非本卡文件，两侧逐条一致）

## 文件索引

| 文件 | 内容 |
| --- | --- |
| ENGINEERING_LOG.md | 工程日志：根因、修复清单、契约同步口径、A/B 矩阵、门禁数字、安全策略变更记录、崩溃恢复过程 |
| baseline_ab_25b96e8.txt | A/B 证伪：A 基线 RED（6F/3P，失败原因=文案/契约断言）+ B 修复提交 GREEN（9/9） |
| baseline_vitest_full.txt | 基线 25b96e8 全量 vitest 724/724（纯基线，D9 套件排除） |
| baseline_eslint.txt | 基线 eslint：0 errors / 8 warnings（既有告警归属证明） |
| gate_vitest_full.txt | 修复提交 cf39e48 全量 vitest 733/733 rc=0 |
| gate_build.txt | 修复提交 build：vue-tsc + vite rc=0 |
| gate_eslint.txt | 修复提交 eslint：rc=0，0 errors / 8 warnings（与基线一致） |

日志按仓库惯例以 `.txt` 入库（.gitignore 排除 `*.log`）。