# v1.3 FE-RETIRE-DELETE-CONT2 证据包（t_83caba31）

分支 `v1.3/retire-delete-fe`，worktree `.worktrees/t_37998528`。
代码提交：`2303c15`（前卡检查点）→ `ff6ddaa`（本卡续做收尾）。证据提交哈希见 git log。
未 push、main 未动。

## 门禁终态（最终提交树实跑）

| 门禁 | 结果 | 证据 |
|---|---|---|
| vitest 全量 | **60 files / 1080 tests 全绿**（基线 1060+） | 01_vitest_full.txt |
| vue-tsc | 0 error | 02_vue_tsc.txt |
| build | ✓ built in 13.99s | 03_build.txt |
| eslint | 0 error / 8 warning（全在 ProfileEditorView/RuntimeDetailView，基线既有，非本卡文件） | 04_eslint.txt |
| 三护栏 | apiClient + channelContract + configPublishRefreshRefs **39/39** | 05_guardrails.txt |
| 契约 md5 | **9ac54d25cb1dde8aaa26be6beb2fe98d** FE 快照 ≡ 后端 bd6bc94 源 ≡ monorepo 根 | 本文 + 工程日志 |
| config_schema.py | FE 快照 ≡ BE 单源 md5 ab7a87fec6ec1104720eb653a9be827d | 工程日志 |

## 证伪（基线红 → 修复绿）

- 基线 `2303c15` 临时 detached worktree（软链主仓 node_modules/.env），注入本卡新测试 →
  **8 红**：WIRE B3×2（mock 四字段缺失）、VIEW A1 退役入口、A1 受保护对话框、A2 模板删除置灰、
  B1 悬挂、B2 试点提示、B3 文案消费。红输出：06_falsification_baseline_red.txt。
- 修复后同套件 **54/54 绿**（v13 20 + cvd 11 + def017 23）：07_falsification_fixed_green.txt。
- 基线 worktree 已 `git worktree remove --force` 清理。

## 文件索引

- 01_vitest_full.txt — 全量 1080 绿（最终树）
- 02_vue_tsc.txt — typecheck 0
- 03_build.txt — vite build
- 04_eslint.txt — 0err/8warn
- 05_guardrails.txt — 三护栏 39/39
- 06_falsification_baseline_red.txt — 基线 2303c15 八红
- 07_falsification_fixed_green.txt — 修复后 54/54
- 08_golden_fixture_diff.txt — golden fixture 对 2303c15 的 diff（恰 7 处越界文案 + 锚点）
- be_golden_probe4.py — 对 bd6bc94 再生 golden 的后端探针（输入集与 v3 逐字一致）
- ENGINEERING_LOG.md — 工程日志
- README.md — 本文
