# 审批 R2 MAJOR-N1 修复证据（t_259da1d1）

| 文件 | 内容 |
|---|---|
| `probe_reviewer_r2.py` | **审查方**自建探针（R2 报告附件，逐字取自 `review/approval-be-r2@2a8ea28`，未改动一行），11 用例 / 69 个 `[PROBE]` 观测点 |
| `probe_after_fix.log` | 修复树复跑：**69 PASS / 0 FAIL**（基线 `docs/evidence/approval_r2/probe_final.log`：65 PASS / 4 FAIL，即 P02d/P09g/P10a/P11b 四条安全 FAIL 全转 PASS） |
| `targeted_approval_suites.log` | 审批核心 4 套件：57 passed |
| `targeted_regression_suites.log` | 审批/通道/工具回归 9 套件：176 passed |
| `full_pytest.log` / `full_pytest.xml` | 全量 `tests/`：1013 例 = 1011 passed / 0 failed / 2 skipped / exit 0（504.51s，junit 权威计数） |
| `_junit_summary.py` | junit 计数读取小工具（`tests/failures/errors/skipped` + 失败清单） |

复跑（隔离 worktree）：

```bash
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    docs/evidence/approval_r2_fix/probe_reviewer_r2.py -q -s
```

修复说明见 `docs/fix_log_backend_approval_r2_minor1_20261124.md`。
