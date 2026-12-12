# AUD-004/005 证据清单（口径以本文件为准）

卡：`t_a9a16bb2`（AUD-004/005 修复）+ `t_76f86906`（撤回夹带断言 / 更正证据口径）
检查时间：2026-11-24；仓库：`backend/flash-agent-backend`

## 0. 一句话

历史文件里只有 `regression_before_fix.xml` 与本卡功 **能** 相关且真实；
`full_suite_after_fix.xml` 的「0 failed」**不成立**（它的树含兄弟卡在途代码）。
2026-11-24 起以本目录新的四份 JUnit 为准，全部在**干净 detach worktree**里跑
（`git status --porcelain` 为空，无任何在途未提交改动）。

## 1. 文件逐项说明

| 文件 | 树 | 计数 | 性质 |
|---|---|---|---|
| `regression_before_fix.xml` | 共享工作树快照（两处修复临时还原） | tests=2 failures=2 | **真实**：AUD-004 fail-open（`'replied'=='rejected'`）+ AUD-005 死锁（修复版本永不送达）。注意：该快照**同时含**兄弟卡 AUD-001/003 的在途代码，不能当作「只含本卡改动」的全量证据。 |
| `full_suite_after_fix.xml` | 共享工作树快照 | tests=737 failures=0 | **作废（仅留档）**：把 `test_approval_payload_exposes_control_plane_fields` 记为 passed，而 `3e35170` 的 `approval_payload` 没有 AUD-001/003 的 4 个字段 —— 只有含他卡在途代码的树才可能通过。原修复日志 §4 的「735 passed / 0 failed」由此而来，已在 §4/§7.2 更正。 |
| `full_suite_baseline_4d80395.xml` | 干净 detach `4d80395` | tests=799 failures=4 | 基线（本卡提交之前的 main）。4 条失败全部属兄弟卡（见下）。 |
| `full_suite_after_fix_eb6e5c7.xml` | 干净 detach `eb6e5c7` | tests=839 failures=3 | 本卡撤回断言提交（main `7150494` + 本卡改动）。相对基线**0 新增**失败，且「契约副本」一条已被 `7150494` 修好。 |
| `full_suite_after_fix_89e0465.xml` | 干净 detach `89e0465`（含本卡提交） | tests=851 failures=1 | main tip 全量。唯一红 = `test_end_to_end_provider_500_approval_failed_then_retry`（兄弟卡 `8e6a495` 删掉 `session_journal` 的 `failed→receipts` 分支）。 |
| `full_suite_0failed_1e4f48d.xml` | 干净 detach `1e4f48d`（= `89e0465` + 仅文档提交） | tests=850 failures=0（+1 deselected） | **0 failed 凭证**：deselect 上表那条他卡回归用例（命令见下），其余全绿。 |
| `full_suite_0failed_551795a.xml` | 干净 detach `551795a`（**本卡处置提交**，含撤回断言 + 证据更正） | tests=869 failures=0（+1 deselected） | **验收口径取这一份**：同上 deselect 一条他卡回归用例；相对 `1e4f48d` 多出的 19 条用例全部来自他卡 SEC-007（`b6d7cf3`，`tests/test_sec007_confirmation_gate.py`，全绿）。RT-001（`8e522e0`）在 `551795a` 之后落地，`git merge-base --is-ancestor 8e522e0 551795a` = NO，**不在**该证据树内。 |
| `diagnostic_89e0465_plus_receipts_restore.xml` | 干净 detach `89e0465` + 按 `6f8f76b` 恢复 `runtime/session_journal.py`（46 行） | tests=851 failures=2 | **诊断**：证明「一行回滚」修不好他卡那条红 —— 该用例转绿，但 AUD-007 的 `test_failure_notice_is_journaled_into_session`、`test_journal_records_every_terminal_status[failed]` 转红（会话写入口径冲突）。 |

## 2. 复现命令（干净树）

```bash
cd backend/flash-agent-backend
git worktree add --detach /tmp/wt <commit> && cd /tmp/wt
git status --porcelain          # 必须为空
/path/to/backend/flash-agent-backend/.venv/bin/python -m pytest -o addopts="" \
    --junitxml=/tmp/junit.xml
# 0 failed 那份额外加：
#   --deselect tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry
```

## 3. 失败归因（均非 AUD-004/005）

- `test_end_to_end_provider_500_approval_failed_then_retry`：`6f8f76b` passed → `8e6a495` failed
  （`git diff 89e0465:runtime/session_journal.py 6f8f76b:runtime/session_journal.py` = 纯 +46 行，
  即 `failed` 回执只进 `receipts` 的分支被删）。属 AUD-001/003 / AUD-007 的语义冲突，本卡不处置（详见修复日志 §7.4）。
- `test_fr013_test_center::*`（2 条）+ `test_openapi_contract_sync::*[docs/contracts/openapi.json]`：
  由 `4d80395`（FR-012/013）引入，在其后续提交（`aade374` / `7150494`）上已修复 ——
  在 `89e0465` 的全量里这 3 条均已 passed。
