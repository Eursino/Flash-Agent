# 证据：审批 R3 MAJOR-N1 修复（规范化贯穿校验 + 执行双侧）

被审提交 `ff2fa21` → 本卡修复（分支 `t_259da1d1`）。修复说明见
`docs/fix_log_backend_approval_r3_n1_20261124.md`。

| 文件 | 内容 |
|---|---|
| `probe_approval_r3.py` | 审查方 R3 探针原文（82 观测点 / 13 种 evil MCP 变异），**未改动**，供逐字复跑 |
| `probe_before_fix_baseline.log` | 修复前（`ff2fa21`）本卡亲跑：**78 PASS / 4 FAIL**（3.5 / 6.3 / 10.1 / 10.2） |
| `probe_after_fix.log` | 修复后：**80 PASS / 2 FAIL**（6.3 = R3-N2 范围外；3.6 判据方向反转，见下） |
| `recheck_probe_3_6.py` / `recheck_probe_3_6.log` | 3.6 补充观测：`tool_name` 别名**真的执行**且 `executed_args == 审批参数`（探针原判据 `calls == []` 是修复前的口径） |
| `new_tests_on_baseline.log` | 新增 12 例在未修复基线上：**7 failed / 5 passed** |
| `new_tests_after_fix.log` | 新增 12 例在修复后：**12 passed** |
| `targeted_suites.log` | 定向审批/通道/FR-012/效果账本 11 套件：**146 passed** |
| `full_pytest.log` / `full_pytest.xml` | 本卡分支全量：**1025 例 / 1023 passed / 0 failed / 0 errors / 2 skipped**（359.67s） |

复跑：

```bash
cd <本卡 worktree>
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider probe_approval_r3.py -q -s
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider recheck_probe_3_6.py -q -s
```
