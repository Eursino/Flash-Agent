# 工程日志 · v1.2 W4-R2-FIX-BE2（MINOR-1：config 回执 revoked 终态保护）

- 卡片：`t_016a0a85`
- 分支：`v1.2/w4-r2-fix-be2`（基线 `b0ff65a`，独立 worktree）
- 输入：`docs/code_review_report_v12_w4_r2_fix_be_r1.md` §4 MINOR-1

## 1. 决策

1. **闸放服务层，不放 handler**：`mark_applying` / `mark_applied` / `mark_failed` 是配置回执
   唯一的写库入口；在入口统一 `require_config_receipt_runtime()`，未来新增入口也绕不过。
   R1 报告建议「mark_applied/mark_failed 或 handle_inbound 设备级入口」；选前者因影响面最小、
   不改变 `CONFIG_FETCH`（只读）等既有行为的错误语义。
2. **闸必须先于任何写库**：`handle_inbound` 捕获 `ApiError` 后 `_dispatch` 仍会 `commit`，
   且三个函数原本先写 assignment 再读 runtime。因此 `mark_failed` 的 runtime 读取与
   `mark_applying` 的版本读取都移到闸之后；`mark_failed` 尾部重复 `db.get(Runtime)` 删除。
3. **错误码同口径**：`403 RUNTIME_REVOKED`，与 HELLO / 心跳一致；Hub 既有
   `REVOKED_ERROR_CODES` 兜底会在 NACK 后立刻断连（无需新增 Hub 逻辑）。
4. **CONFIG_PREPARED 一并收口**：它虽不写 `runtime.status`，但会改写对账账本
   （`reconcile_status=applying`），属同一终态保护面；基线直读证实 revoke 后仍会写。

## 2. 时间线（UTC）

| 时间 | 动作 | 结果 |
|---|---|---|
| 08:00 | `kanban_show` 就位；读 R1 报告 §4 MINOR-1 / §2.1 旁路表 / P1-1 修复模式 | 根因一致 |
| 08:05 | 建独立 worktree `scratch/w4r2b2/wt`（`v1.2/w4-r2-fix-be2` @ `b0ff65a`） | 基线确认 |
| 08:15 | 全仓 grep `runtime.status =` / `update(Runtime)` / Node 同列 | 仅 config 两处未受保护 |
| 08:25 | 代码：`require_config_receipt_runtime` + 三个回执入口前置闸 | 272 行（含用例） |
| 08:35 | 新用例 5 条；修复树 **5 passed** | 绿 |
| 08:40 | 基线 detached worktree 同用例 **4 failed / 1 passed**（ACK 而非 NACK / DID NOT RAISE） | 红 |
| 08:45 | 基线直读探针：`online` / `degraded` / `applying` | MINOR-1 原症状确认 |
| 08:50 | 检查点提交 `5d57c9a`（代码 + 用例） | 只 add 两路径 |
| 08:52 | 定向回归 13 文件 **60 passed** | 0 failed |
| 09:15 | 全量 PG 矩阵 **2324 passed / 8 skipped / 0 failed**（1175.19s） | 0 failed |
| 09:20 | 契约单跑 **2 passed**；`migrations/`、`console/api/`、`shared/protocols/` diff 为空 | 无契约变更 |
| 09:22 | 凭据真实值扫描 `real_value_hits=0`（1581 文件 / 29,091,277 B） | 0 |
| 09:25 | 证据包 + 本日志提交 | 待完成 |

## 3. 未改动/不在本卡

- MINOR-2（`request_disconnect` 失败无日志）、MINOR-3（设备端 4001 无限重连）按 R1 报告建议
  留待后续卡；本卡只收口「终态可被回执覆盖」。
- 未 push；`main` 未动（本地 `main` 仍 `32d42f4`；评审基线分支 `v1.2/w4-r2-fix-be` 未变）。

## 4. 证据

`docs/evidence/v12_w4_r2_fix_be2/README.md` + `artifacts/`（基线红/复活性直读/修复绿/定向回归/
全量矩阵/junit/PG 版本/写入路径审计/凭据扫描）+ `scripts/`（复跑与探针）。
