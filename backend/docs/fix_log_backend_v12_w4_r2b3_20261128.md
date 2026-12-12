# 工程日志 · v1.2 W4-R2-FIX-BE3（TOCTOU 原子收口：`revoked` 终态条件 UPDATE / 行锁）

- 卡片：`t_c8a27d8c`
- 分支：`v1.2/w4-r2-fix-be3`（基线 `bf2c2db` = backend origin/main，独立 worktree）
- 输入：`docs/code_review_report_v12_w4_r2_fix_be2_r1.md` §7 **MINOR-1**（终态闸 check-then-write 的残余并发窗口）

## 1. 决策

1. **行锁放服务层，做统一闸**：新增 `console/services/revocation_guard.py`，
   `lock_runtime_for_write` / `lock_node_for_write` = `SELECT ... FOR UPDATE` +
   `populate_existing`，锁持有到本事务 commit。`require_config_receipt_runtime`
   （三个回执入口共用）与心跳 / HELLO 全部改走它 —— 未来新增入口也绕不过。
2. **为什么不用「只在写 status 时条件 UPDATE」**：回执/心跳一个事务里还写对账账本
   （`ConfigAssignment`）、版本聚合等；只把 status 那一句改成条件 UPDATE 的话，
   「注销已提交」时账本仍会被在途回执改写。行锁把**整个回执事务**与注销串行化，
   语义是「回执先发生 / 注销先发生」二者之一，不存在半写。
3. **断连收尾用条件 UPDATE**：`mark_device_offline` 允许行已删、且是幂等收尾，
   用 `UPDATE ... WHERE status <> 'revoked'` + `rowcount` 判定最贴合既有语义
   （`rowcount=0` → 忽略本次 offline 写，不抛错）。
4. **HELLO 一并收口**：HELLO 写 `status='online'`，与心跳同窗口；两行改动即可同口径，
   避免「心跳关了、握手仍能复活」。
5. **`populate_existing`**：`FOR UPDATE` 必须拿到锁下当前行；否则会话身份映射里的旧
   `status` 会让判断退化为 check-then-write（R1 INFO-4 讨论过陈旧读）。
6. **方言**：v1.1 D1=A 起 PG 是唯一后端、SQLite fail-closed，卡面「双方言一致」收敛为
   单一 PG 行锁语义；条件 UPDATE 本身方言中立，模块内 0 方言判断。

## 2. 时间线（UTC）

| 时间 | 动作 | 结果 |
|---|---|---|
| 09:00 | `kanban_show`；读 R1 报告 §7 MINOR-1 / §3 写库路径表 | 根因确认 |
| 09:01 | 建独立 worktree `.worktrees/t_c8a27d8c`（`v1.2/w4-r2-fix-be3` @ `bf2c2db`） | 基线确认 |
| 09:02–09:08 | 新增 `revocation_guard.py`；改 `config_service.require_config_receipt_runtime`、`record_heartbeat`(R/N)、`mark_device_offline`、`_handle_hello`(R/N) | 5 文件 +405/−42 |
| 09:09 | 新用例 4 条在修复树 **4 passed** | 绿 |
| 09:10 | 基线 detached worktree 同用例 **3 failed / 1 deselected** | 红 |
| 09:12 | 定向回归 11 文件 **204 passed** | 0 failed |
| 09:13 | 检查点提交 `97c2212`（代码 + 用例；只 add 本卡路径） | — |
| 09:14–09:34 | 全量 PG 矩阵 **2328 passed / 8 skipped / 0 failed**（1173.89s） | 0 failed |
| 09:35 | `replay.sh {base,fix,regress}` 落盘证据：3 failed / 4 passed / 208 passed | 一致 |
| 09:36 | 契约 **2 passed**；`migrations/ console/api/ shared/protocols/` diff **空**；凭据 `real_value_hits=0` | 无契约变更 |
| 09:38 | 交错探针首跑：APPLIED/HEARTBEAT 基线仍显 revoked —— 定位为 SQLAlchemy 只 UPDATE **变更列**（回执前后都 online → 不写 status） | 探针自身口径修正 |
| 09:39 | 用例/探针改为**真实 status 变更**（APPLIED: offline→online；HEARTBEAT: online→degraded） | 见 §3 |
| 09:40 | 复跑：基线 **3 failed**、修复 **4 passed**、定向 **208 passed**；探针基线 `online/degraded/degraded` vs 修复 `revoked ×3` | 红→绿 |
| 09:42 | 证据包 + 本日志 | 待提交 |

## 3. 关键坑（探针口径）

- **SQLAlchemy 只 UPDATE 变更列**：如果回执前后 `status` 都是 `online`，
  基线也不会把 `status` 写进 UPDATE —— 探针会「假绿」。必须让回执产生真实状态迁移
  （offline→online / online→degraded）才量得到「终态被覆盖」。
- **`ensure_assignment` 首次创建会 `flush()`**：第一次调用会提前把心跳的 pending
  写落库并抢到行锁，窗口被吃掉。心跳探针先预建 assignment，钩子才落在
  「闸后、flush 前」。
- **钩子点**：`config_service.ensure_assignment` 在三条回执与心跳里都位于
  「闸之后、最后一次 flush 之前」，用它做停点对基线与修复树都成立。

## 4. 未改动 / 范围外

- `plane._sweep_offline`（周期清扫）、`enroll`（一次性令牌）两条同类 read-then-write
  窗口不在本卡范围，已在证据包 README §6 如实登记，建议后续卡按同口径收口。
- 未 push；`main` 未动（本地 `main` 仍 `32d42f4`，origin/main `bf2c2db` 不变）。

## 5. 证据

`docs/evidence/v12_w4_r2_fix_be3/README.md` + `artifacts/`（基线红 / 状态直读红绿 / 修复绿 /
定向回归 / 全量矩阵 + junit / 契约 / diff / 写入路径审计 / PG 版本 / 凭据扫描）+ `scripts/`
（复跑、基线探针、PG 版本、凭据扫描）。
