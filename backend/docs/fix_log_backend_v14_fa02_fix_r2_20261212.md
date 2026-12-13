# 工程日志 — [v1.4.0][FA-02 微修·R2] 2 项新 MINOR 清零

## 元数据

- 任务：`t_0aa5cfae`
- 角色：backend_dev
- 仓库：`backend/flash-agent-backend/.worktrees/v14-fa02`
- 分支：`v1.4/fa02-builder`
- 起点：`fd43f87`
- 权威审查报告：`docs/code_review_report_fa02_r2.md` §八（approved=true，0 BLOCKER / 0 MAJOR，本卡仅 2 项新 MINOR）

## 执行摘要

本轮仅修复 MINOR-N1 / MINOR-N2，未重写 R1/R2 已闭环修复与测试，未修改生产代码，未重跑全量矩阵，未处理 INFO 项。

## 逐项修复

| 项目 | commit | 修前 → 修后 | 状态 |
|---|---|---|---|
| MINOR-N1 证据 README 入口 | `d49f317` | 直接运行 pytest 脚本报 `ModuleNotFoundError: tests` → 改为 `FA02_OUT=... python -m pytest -o addopts="" -q scripts/probes/fa02_equivalence_probe.py` 并亲自重放 1P | 清零 |
| MINOR-N2 conversation-present legacy 覆盖 | `3b1a296` | 仅无 metadata 14 键断言 → 新增含 conversation 时 legacy 子集逐键相等断言；绿 1P，scratch 变异 `executed_tools` 后红 1F | 清零 |

## 验证结果

- N1 before：`n1_before.log`，exit=1；after：`n1_after.log`，1 passed / exit=0；`replay_after.json` 已生成。
- N2 green：`n2_green.log`，1 passed；mutation red：`n2_mutation_red.log`，1 failed，失败差异为 `executed_tools: 2 != 1`；变异已还原，scratch worktree 已删除。
- 构建器 + FA-01 + FA-02 R1（含新增 1 项）：**45 passed / 0 failed / 0 errors**。
- `ChannelRunResult` 相关四个文件：**31 passed / 0 failed / 0 errors**。
- 凭据扫描：3 个真实 PASSWORD 值扫描本卡新增/改动文件，**0 命中**；报告 `docs/evidence/v14_fa02_fix_r2/credential_scan_r2.json`。
- 全量矩阵未重跑；沿用 R2 审查已核验的 2779 tests / 0 failures / 0 errors / 8 skipped。

## 纪律与交付

- 两项修复分别立即检查点 commit；提交只 `git add` 本卡路径。
- 宿主机零项目容器；测试仅使用合成 loopback 替身。
- 生产代码 `runtime/` 零改动；变更限于测试与证据文档。
- 证据目录：`docs/evidence/v14_fa02_fix_r2/`
- 工程日志：本文件
