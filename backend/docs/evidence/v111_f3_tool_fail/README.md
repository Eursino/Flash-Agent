# 证据包：v1.1.1 F3 P1-1 / P2-1（工具级执行失败 → failed 可重试 + partial 明细）

- **卡片**：`t_164d4d47` [v1.1.1][F3 P1] 工具级执行失败被记为 executed（审批回执失真/无重试）
- **基线**：`main@227ea8a`（部署环境 http://192.168.112.55 复测所用 backend）
- **分支**：`v1.1.1/fix-f3-tool-fail`；**代码 commit** `1974ac4`；证据 commit 见本包所在 commit
- **来源**：`docs/test_report_v111_journey.md` §4 P1-1 / P2-1；复测证据
  `docs/evidence/test_v111_journey/api/f3_6_failed_retry.json`（审批 `2eff83eb…`）、
  审批 `4f900c44…`（partial 明细缺失）
- **工程日志**：`docs/fix_log_backend_v111_f3_tool_fail_20261127.md`
- **纪律**：只 `git add --` 本卡路径；**未 push、未改 main、未触碰前端**

## 0. 文件清单

| 文件 | 内容 |
|---|---|
| `baseline_red_227ea8a.log` | 新用例原样拷进基线 worktree（`git worktree add --detach … 227ea8a`）→ **7 failed / 1 passed** |
| `new_tests_green.log` | 修复树 `tests/test_v111_f3_tool_fail.py` → **8 passed** |
| `targeted_green.log` | 定向回归 16 个审批/企微/local_exec/Provider 同族文件（真实 PG env）→ **239 passed / 0 failed** |
| `pg_matrix.log` / `postgres_matrix.xml` / `pg_matrix_summary.txt` | PG 全量矩阵 **1582 tests / 0 failures / 0 errors / 8 skipped（913.02s）**，JUnit 交叉核对 |
| `junit_reconcile.log` | 与集成基线（`docs/evidence/v111_integrate/postgres_matrix.xml` = `227ea8a`）逐用例对账：**+8**（恰好本卡新用例），0 丢例 |
| `contract_sync.log` | 三份 `openapi.json` sha256 逐字节一致 + `test_openapi_contract_sync` 2 例 PASSED |
| `credentials_scan.log` | 凭据扫描（`secret/*.env` 的 6 个真值扫改动面 + 证据包）→ **0 命中** |
| `scripts/leak_check.py` | 上述扫描脚本（可复跑；命中只打印 `文件:行号`） |

## 1. 缺陷（复测口径，逐条对照）

| 项 | 复测实际（227ea8a） | 修复后 |
|---|---|---|
| **P1-1** 工具 `is_error`（`TOOL_NOT_FOUND`） | `status=executed`、`executed=true`；回执「**已批准并真实执行**：根据工具结果… 本次执行工具：local_exec」；再批准 `already_executed`（无重试） | `status=failed`、`executed=false`、释放领取权；回执「审批已通过，但本次执行失败…**可再次回复「批准 <id>」重试**」+「失败的调用：- local_exec：TOOL_NOT_FOUND」；再批准 → 真实执行 1 次 → `executed` 且 `executed_tool_calls` 全 `ok=true` |
| **P2-1** partial 回执称「成功 1 次」 | `result.executed_tool_calls=[]`（明细不可核验） | `result.executed_tool_calls=[{call_id,name,ok:true,error_code:null}]`，且与审批项 `executed_tool_calls` 同构 |

## 2. 证伪：基线红 → 修复绿（同一份用例文件，只换被测树）

| 树 | 结果 |
|---|---|
| 基线 `227ea8a` | **7 failed / 1 passed** |
| 修复 `1974ac4` | **8 passed** |

基线红原文（`baseline_red_227ea8a.log:45-52`）——与 tester 的企微回执逐字一致：

```
E  AssertionError: HandleResult(status='approval_executed', …, reply='已批准并真实执行：
E    根据工具结果：共找到 2 条记录。
E
E    本次执行工具：local_exec', reason='EXECUTED')
E    assert 'approval_executed' == 'approval_failed'
```

唯一在基线也绿的是 `test_runner_failure_without_tool_results_stays_retryable_failed`
（Runner/Provider 级失败的既有行为，本卡只做回归护栏）。

## 3. 定向回归

16 个同族文件 + 本卡新用例，真实 PG env：**239 passed / 0 failed（53.25s）**
（`targeted_green.log`），覆盖：企微通道/协议/媒体/接线、审批安全语义、审计工具链、
SEC-008 审批调用绑定、F3P0 文本审批与 R1 重放、local_exec 技能工作区、D9×F3P0 交叉、dry-run、Provider 故障。

## 4. PG 全量矩阵

- 命令：`FA_SECRET_DIR=/opt/data/projects/flash-agent/secret JUNIT_DIR=… PYTHON=<venv>/bin/python scripts/test_matrix.sh postgres -p no:randomly`
- 结果：**1582 passed / 0 failed / 0 errors / 8 skipped / 913.02s**；JUnit 交叉核对
  `tests=1582 failures=0 errors=0 skipped=8`（不靠日志末行）
- 8 个 skip 与集成基线**完全相同**且都是环境门控（7 条需 `pg_dump`/`pg_restore` 客户端 + 1 条 64 位平台符号位），与代码无关
- 对账（`junit_reconcile.log`）：`baseline(227ea8a) - new = 0 丢例`；`new - baseline = 8`
  恰为本卡新增用例。另有 `test_openapi_contract_sync` 的 2 条**参数化路径**在两边按各自 worktree
  绝对路径命名（非丢例/新增），两棵树都各 2 例 PASSED。

> 本机 worktree 布局下该参数化会命中「本仓库副本 + 仓库级副本」两条；项目级共享副本
> `/opt/data/projects/flash-agent/docs/contracts/openapi.json` 另用 sha256 证明与仓库副本
> 逐字节一致（`contract_sync.log`），因此项目级参数同样成立。

## 5. 零泄漏自检

`/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python docs/evidence/v111_f3_tool_fail/scripts/leak_check.py`
→ `scanned: 6 files / 178816 bytes; secret_values: 6; hits: 0; verdict=NONE`。

## 6. 复跑命令

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_164d4d47
# 定点
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest -o addopts="" tests/test_v111_f3_tool_fail.py
# 全量（PG）
FA_SECRET_DIR=/opt/data/projects/flash-agent/secret JUNIT_DIR=/tmp/x \
  PYTHON=<repo>/.venv/bin/python scripts/test_matrix.sh postgres -p no:randomly
# 基线红（证伪）
git -C <repo> worktree add --detach /tmp/f3p1base 227ea8a
cp tests/test_v111_f3_tool_fail.py /tmp/f3p1base/tests/ && cd /tmp/f3p1base && \
  PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest -o addopts="" tests/test_v111_f3_tool_fail.py
```
