# 证据包：v1.1.1 FIX-F3P0-fix（R1 MAJOR-1 + 6 MINOR 收口）

- **卡片**：`t_2730a8e3`
- **分支**：`v1.1.1/fix-f3p0`（基线 `057ff5a`）→ 修复 commit `5ac1af5`
- **审查依据**：`docs/code_review_report_v111_fix_f3p0_r1.md` §6 MAJOR-1、§7 MINOR-1~6、§9 security MINOR-3
- **工程日志**：`docs/fix_log_backend_v111_f3p0_fix_r1_20261127.md`
- **纪律**：只 `git add --` 本卡 7 个路径；未 push、未改 main、未触碰前端

## 0. 文件清单

| 文件 | 内容 |
|---|---|
| `baseline_red_057ff5a.log` | 新用例原样拷进基线 worktree（`git worktree add --detach … 057ff5a`）跑出的 **16 failed / 4 passed** |
| `new_tests_fixed.log` | 修复树 `tests/test_v111_f3p0_fix_r1_failed_retry.py` **20 passed** |
| `targeted_green.log` | 定向回归 18 文件（真实 PG env）**273 passed / 1 skipped / 0 failed** |
| `targeted_green_audit_keyset.log` | 精确键集断言补 `decided_by_verified` 后复跑 **86 passed** |
| `contract_sync.log` | 等价仓库布局下 `test_openapi_contract_sync` **2 passed** |
| `contract_project_copy_diff.log` | 项目级共享副本 vs 本卡仓库副本的叶子差异（MINOR-6 豁免依据） |
| `pg_matrix.log` / `postgres_matrix.xml` | PG 全量矩阵（真实 PG 16，JUnit 交叉核对） |
| `credentials_scan.log` | 凭据扫描：改动面 + 证据包 → **0 命中** |

## 1. 修复清单（摘要，逐条论证见工程日志 §1/§2）

| 项 | 处置 | 落点 |
|---|---|---|
| **MAJOR-1** failed 被当终态 | **修复**：闸门 `state not in {"pending","failed"}`；`failed` 走同一 `approve()` 重新领取并重放（恰 1 次）；真终态仍不可翻转；重试不覆盖首次决策人 | `runtime/channels/wecom.py::_handle_approval_command` |
| MINOR-1 有效期文案/派生字段 | **修复**：剩余时间文案、`extend()` 重新计时、`approval_payload(ttl_seconds=…)` 派生历史项 `expires_at` | `wecom.py`（`approval_remaining_seconds` / `approval_notice` / `extend` / `approval_payload`）+ `manager.py` |
| MINOR-2 拒绝分支无结构化留痕 | **修复**：`_log_approval_denial` 落 `approval_command_denied` 事件（4 个拒绝分支） | `wecom.py` |
| MINOR-3（security）approvers 无校验 | **部分修复**：保存侧格式校验/规范化 + `decided_by_verified` 标记；**豁免**存在性/active/`channels:write`（需 Console DB+RBAC，v1.2 F3 P1） | `channel_schema.py`、`wecom.py`、`schemas.py`、契约 |
| MINOR-4 approvers∩allowed_users 静默忽略 | **修复**：保存侧 400 并指出缺失 userid（`allowed_users` 留空时跳过） | `channel_schema.py` |
| MINOR-5 业务数字话术被吞 | **修复**：纯数字单号不存在 → 回落 agent；uuid 形态未知单号仍 `approval_not_found` | `wecom.py` |
| MINOR-6 项目级契约副本被并行卡覆盖 | **豁免**（跨分支并集，见 §5） | 共享文件不改写 |

## 2. 证伪：基线红 → 修复绿

同一份新用例文件（`tests/test_v111_f3p0_fix_r1_failed_retry.py`，20 例）只换被测树：

| 树 | 结果 |
|---|---|
| 基线 `057ff5a` | **16 failed / 4 passed** |
| 修复 `5ac1af5` | **20 passed** |

基线里的 MAJOR-1 原文（`baseline_red_057ff5a.log:29`）：

```
E  AssertionError: HandleResult(status='approval_already_decided', …, reason='ALREADY_DECIDED')
E    reply='审批指令未执行：审批单 d0eb775f-… 已处理过（当前状态：failed），本次「批准」不会改变结果，也不会重复执行。'
E  assert 'approval_already_decided' == 'approval_executed'
```

修复树上的同一条链路（`new_tests_fixed.log`）：

1. `批准 <id>` → `approval_failed`，回执「审批已通过，但本次执行失败…可再次回复『批准 <id>』重试」，
   审批项 `status=approved / failed=true / executed=false`，`runtime.executed == []`；
2. 再次 `批准 <id>` → **`approval_executed`**，`runtime.executed == [PENDING_CALL]`（**恰 1 次**），
   凭据重签 2 次，审批项 `executed=true / failed=false`；
3. 第三次 `批准 <id>` / 对 `rejected` 项 `批准` → **`approval_already_decided`**，执行数不变
   （真终态不可翻转，参数化 2 例）；
4. 审计不串台：`decided_actor=ZhuJun`、`decision_msg_id` 仍是**首次**决策消息；事件流里有 1 条
   `approval_command(retry=true)`；
5. 第二处（`no_runner`）：`approval_no_runner` 回执同样可重试 → 接上 runner 后 `approval_executed`，
   恰好重放 1 次。

## 3. 定向回归

18 个审批/企微/审计同族文件 + 本卡新用例，真实 PG env：**273 passed / 1 skipped / 0 failed（72.62s）**
（`targeted_green.log`）。唯一 skip 为既有的平台符号位用例。

补 1 个精确键集断言（`test_audit_tool_chain_approval` 的 `approval_payload` 键集新增
`decided_by_verified`，属**新增键**）后复跑 4 文件：**86 passed / 0 failed**。

## 4. PG 全量矩阵

- 布局：等价真实仓库布局 `scratch/r1/confsync/backend/wt`（`5ac1af5`）+ `scratch/r1/confsync/docs/contracts/openapi.json`
  （使「项目级契约副本」参数真的执行）
- 命令：`FA_TEST_PG_URL=…(secret/pg.env 注入) FA_TEST_DB_DIALECT=postgres pytest -m "not sqlite_only"`
- 结果：**1535 collected / 1527 passed / 8 skipped / 0 failed / 901.93s**；JUnit 交叉核对
  `tests=1535 failures=0 errors=0 skipped=8`（不靠日志末行）。
  8 个 skip 全部是环境门控、与代码无关：7 条需要 `pg_dump`/`pg_restore` 客户端
  （本机未配 `FA_PG_DUMP_BIN`/`FA_PG_RESTORE_BIN`，复审自建 ssh shim 才跑得起来）+
  1 条 `test_fs_guard::test_f_type_read_is_unsigned`（64 位平台符号位，既有预期跳）。
  与复审基线 1515 collected 的差值 = 本卡新增 20 例（1515 + 20 = 1535）。

## 5. 契约

- 重导：`scripts/export_openapi.py --repo-output docs/contracts/openapi.json`（仓库副本，
  diff 纯增量：`ChannelApprovalOut.decided_by_verified` + `approvers` 描述，108 paths 不变）。
- `test_openapi_contract_sync`：**2 passed**（仓库副本 + 等价布局项目级副本，见 `contract_sync.log`）。
- **MINOR-6（豁免证据）**：真实项目级共享副本 `/opt/data/projects/flash-agent/docs/contracts/openapi.json`
  vs 本卡仓库副本 → **缺本卡 33 个叶子**（`approval_ttl_seconds` 全套、`approvers`、
  `expires_at`/`decided_via`/`decided_actor`/`decided_by_verified`），同时**含 FIX-D9 的 6 处
  `allowed_users` 描述改写**（另一张未合入本卡分支的卡）。两分支并集无法由任一根树单独导出 ⇒
  按复审 §7 MINOR-6 结论由合并/发布流程统一重导；本卡不改写该共享文件，以免回退 FIX-D9 的契约内容。

## 6. 凭据零泄漏

复用 `docs/evidence/v111_f3p0/scripts/leak_check.py`（读取 `secret/*.env` 真实取值，长度 ≥ 8，
逐字节比对）：改动面 7 文件 + 本证据包 5 文件 = **12 文件 / 773,078 B / 7 个真实取值 → 0 命中**
（`credentials_scan.log`）。

## 7. 纪律与过程事故

- 本卡只在 `v1.1.1/fix-f3p0` 的 worktree（`.worktrees/t_8f69926e`）修改，`git add --` 仅列本卡 7 个路径。
- 过程事故（已复原、无残留）：首次重导契约时 `--output ../../docs/contracts/openapi.json`
  相对 worktree 解析到了**主仓** `backend/flash-agent-backend/docs/contracts/openapi.json`
  （`v1.1.1/fix-be` 的工作树）。已 `git checkout -- docs/contracts/openapi.json` 还原，
  主仓 `git status` 干净；此后矩阵与契约用例一律在 `scratch/*/confsync` 等价布局里执行。
