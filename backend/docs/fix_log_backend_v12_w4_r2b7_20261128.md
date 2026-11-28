# 工程日志：v1.2 W4-R2-FIX-BE7 —— revoked 终态保护改条件 UPDATE（去 FOR UPDATE，结构消环）

- **卡片**：`t_5d650a78`（人类裁决 B：放弃 FOR UPDATE 行锁路线）
- **分支**：`v1.2/w4-r2-fix-be7`（独立 worktree `backend/.worktrees/t_5d650a78`）
- **基线**：`3cdbca3`（= `origin/main`，含 BE3 `revocation_guard` FOR UPDATE + BE4 锁序）
- **输入**：`docs/code_review_report_v12_w4_r2_fix_be6_r1.md`（MAJOR-1 隐式 FK 环 + P1–P11）、
  `docs/evidence/v12_w4_r2_fix_be6_r1/probe_multir.py`（审查侧 18 条独立探针）
- **提交**：`ad00d25` 代码 + 用例；本文件 + 证据包见后续证据提交
- **结论**：**22/22 新用例绿（基线 7–9 红）**、**定向回归 217 passed / 0 failed**、
  **全量 PG 矩阵 0 failed**、变异 **4/4 承重**、契约 0 行、凭据 `real_value_hits=0`；
  **TOCTOU 保护零回退**、**历史环场景 16 条并发探针 0 死锁**（基线 3 棵树上各 2–4 条确定性 40P01）

---

## 1. 为什么放弃 FOR UPDATE（问题的**结构性**根因）

BE3 把「注销不可被回执/心跳/HELLO 覆盖」做成 `SELECT ... FOR UPDATE` 行锁不变量；
BE4/BE5/BE6 再靠**显式锁序统一**去消灭随之而来的死锁环（R→V、多 R 全序）。
三轮都收敛不掉，根因不是锁序没排好，而是**存在一个显式锁序无法覆盖的锁源**：

PostgreSQL 在插入/更新子行的外键列时，会对**父行**取 `FOR KEY SHARE`（持有到事务结束），
而 `FOR KEY SHARE` 与 `FOR UPDATE` **冲突**（PG 行锁矩阵：`KEY SHARE` 只与 `UPDATE` 冲突）。
它的取得顺序由**子行**的插入顺序决定 —— `fa_runtime_group_members` / `fa_config_assignments`
主键是 uuid4，于是 `canary_service.add_members`（`POST /runtime-groups/{id}/members`）
一次批量插子行时对 `fa_runtimes` 的隐式行锁是**随机排列**，与任何「显式 id 升序」都不共全序。

**本卡实测（真实入口，两棵树同探针）**：

```
# BE6 树（d16c52d，FOR UPDATE 预锁）D10 add_members × publish_version
deadlocks=['second']
CONTEXT: while locking tuple (0,7x) in relation "fa_runtimes"
# BE7 树（条件 UPDATE 预锁）同一探针
deadlocks=[]
```

## 2. 修复：条件 UPDATE + 锁强度换挡（不是又一条锁序）

| 项 | 位置 | 做法 |
|---|---|---|
| 闸（触锁） | `revocation_guard._guard_row` | `UPDATE <t> SET status = status WHERE id=? AND status<>'revoked'`，`rowcount==0` → 404/403 |
| status 写 | `guard_runtime_status` / `guard_device_status` | `UPDATE <t> SET status=?, updated_at=? WHERE id=? AND status<>'revoked'`（**status 本体即条件 UPDATE**） |
| 多 R 预锁 | `guard_runtime_rows` | 按 `runtime_id` **升序**逐个取行写锁（条件 UPDATE） |
| 断连收尾 | `update_device_status_if_not_revoked` | 保持不变（本来就是条件 UPDATE + rowcount 忽略语义） |
| 拆除 | — | `lock_device_row` / `lock_runtime_for_write` / `lock_node_for_write` / `lock_runtime_row` / `lock_runtime_rows`（BE3/BE4 的 `with_for_update` 实现）全部删除 |

**关键点**：`status` 不是主键/唯一键列，普通 `UPDATE` 取的是 **`FOR NO KEY UPDATE`**，
它与子表外键检查的 `FOR KEY SHARE` **互不冲突** ⇒ `fa_runtimes` 上**所有**行锁（无论来自
条件 UPDATE 还是 FK 检查）两两兼容 ⇒ **R↔R 行级等待边根本不存在**。
`tests/test_v12_w4_r2b7_conditional_update.py::test_guard_lock_is_compatible_with_fk_key_share`
是这条性质的产品侧断言（基线：子行插入被挡 = 红；修复：不挡 = 绿）。

**跨表边（R ↔ A/V/N）** 由唯一的取得顺序保证：任何写 A/V/N 的事务**先持有目标 R 行写锁**，
多目标按 `runtime_id` 升序。于是全仓事务的取得序列都是「R（升序）→ A/V/N」，共享同一全序
⇒ 等待图无环（反证：取环上最大的 R 键 `r*`，其持有者只可能等更大的 R 或 A/V/N，
而 A/V/N 的持有者都已先持有自己的 R 键 —— 矛盾）。

## 3. 改动面（`git diff 3cdbca3 HEAD`）

| 文件 | 变更 |
|---|---|
| `console/services/revocation_guard.py` | 重写：条件 UPDATE 四件套 + 模块 docstring（结构无环论证） |
| `console/services/config_service.py` | `publish_version` 预锁全目标；`set_desired`/`hold_desired`/`rollback_runtime` 改 `guard_runtime_row`；`mark_applied`/`mark_failed` 的 status 改条件 UPDATE；`require_config_receipt_runtime` 改触锁闸 |
| `console/services/canary_service.py` | `create_canary` / `batch_publish` / `_expand_next_batch` 第一笔写前 `guard_runtime_rows`（id 升序） |
| `console/services/runtime_service.py` | Runtime/Node 心跳的 status 改条件 UPDATE（`guard_*_status`） |
| `console/control/handlers.py` | Runtime/Node HELLO：触锁闸 + 条件 UPDATE 写 status |
| `console/services/drift_service.py` | `correct` 先取 R 行写锁（锁下读 status） |
| `tests/test_v12_w4_r2b7_conditional_update.py` | 新增 22 例（TOCTOU 零回退 / 锁强度 / 16 条环探针 / 锁序与条件 UPDATE 取证） |

## 4. 验收数字

### 4.1 新用例 A/B（同一文件、同探针，四棵树上跑）

| 树 | 结果 |
|---|---|
| `3cdbca3`（卡面基线，BE4 头） | **7 failed / 15 passed**（6 条 40P01：receipt×publish = P4/P9、receipt(旧版本)×publish = P10、publish×heartbeat；另 TOCTOU-无回退/锁强度/静态门禁 4 条红） |
| `0555d27`（BE5 头） | **9 failed / 13 passed**（create/batch/expand × publish = Q1/Q2、add_members×publish = Q1-FK、receipt×publish） |
| `d16c52d`（BE6 头，被放弃的路线） | **7 failed / 15 passed**（add_members×publish、add_members×batch = MAJOR-1、receipt×publish） |
| **`8aca93a`（本卡）** | **22 passed / 0 failed** |

死锁计数（`deadlocks=['second']` 出现次数，16 条并发探针合计）：
`3cdbca3` **6 次** / `0555d27` **8 次** / `d16c52d` **4 次** / **本卡 0 次**。

### 4.2 其它门禁

| 项 | 数字 |
|---|---|
| 定向回归（16 文件：BE3/BE4 TOCTOU、BE2、心跳、CFG-008、groups、v112 发布、config_center、回滚×3、pg-only、D1b、W1-3） | **217 passed / 0 failed**（153.95s） |
| 全量 PG 矩阵（真实 PG **16.16**，`-m "not sqlite_only"`） | **2363 collected / 2355 passed / 8 skipped / 0 failed**（1226.13s；8 skip = 需 `pg_dump/pg_restore` 客户端工具的环境项，与 BE4 基线同口径） |
| 契约（`migrations/ console/api/ shared/protocols/`） | `git diff 3cdbca3 HEAD` = **0 行** |
| 凭据真实值 | `real_value_hits=0`（1635 文件 / 30.3 MB） |
| 变异 | **4/4 承重**（见 §5） |
| TOCTOU 零回退 | 注销先行 → 回执 403 `RUNTIME_REVOKED` + 对账账本/版本指针**零写入**；注销后行 → 回执先落地、终态仍是 `revoked`（BE3 9 例全绿） |
| revoke 主动断连 | 未改动（`hub.request_disconnect` code=4001 路径原样），`test_v12_w4_r2_revoked_heartbeat` 全绿 |

## 5. 变异（承重证明）

`scripts/mutate_probe.py`（逐组应用 → 跑选择器 → 还原 → sha256 比对）：

| # | 变异 | 预期红 |
|---|---|---|
| m1 | `guard_device_status` 丢掉 `status != 'revoked'` 谓词 | TOCTOU 零回退用例 + BE3 交错用例 |
| m2 | `publish_version` 不再预锁 R | `receipt×publish`、`prelock 在第一笔 A/V 写之前` |
| m3 | 闸在条件 UPDATE 后再补一把 `SELECT ... FOR UPDATE`（回到 BE3 锁强度） | 锁强度（FK KEY SHARE 兼容）、`add_members×publish` |
| m4 | `rollback_runtime` 退回 `db.get`（V→R 与回执 R→V 成环） | `receipt×rollback` |

结果见 `logs/mutation.log`。

## 6. 语料与复跑

```bash
# 新用例（A/B 用：把同一文件拷进基线 worktree 再跑）
FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=... PYTHONPATH=$PWD \
  .venv/bin/python -m pytest -o addopts="" -q -s tests/test_v12_w4_r2b7_conditional_update.py

# 定向回归
... pytest -o addopts="" -q <16 文件>

# 全量 PG 矩阵
... pytest -o addopts="" -q -m "not sqlite_only" --junitxml=.../junit_full.xml

# 变异 / 凭据
python docs/evidence/v12_w4_r2_fix_be7/scripts/mutate_probe.py
python docs/evidence/v12_w4_r2_fix_be7/scripts/scan_credentials.py
```

## 7. 工程日志（时间线，UTC）

| 时间 | 动作 | 结果 |
|---|---|---|
| 14:09 | 读卡 + BE6 R1 报告 + BE5/BE6 fix_log + 审查探针；建 worktree（`3cdbca3`） | 主检出 18 项 `UU`（其它卡）未触碰 |
| 14:14 | 代码审计：全仓 `with_for_update` 唯一实现点 = `revocation_guard.lock_device_row` | 6 处调用点 |
| 14:17 | 重写 `revocation_guard`（条件 UPDATE）+ 改 6 个调用点 | `grep with_for_update` = 0 |
| 14:22 | BE3 TOCTOU 9 例（未改） | **9 passed**（含 `blocked is True` 与锁下重读） |
| 14:24 | 新增 22 例承重探针 | 修复树 **22 passed** |
| 14:26 | A/B：`3cdbca3` / `0555d27` / `d16c52d` | 7 / 9 / 7 红（40P01 6 / 8 / 4 次） |
| 14:31 | 检查点 commit `8aca93a`（只 add 本卡路径）；随后 `mark_failed` 解绑未使用返回值 → amend 为 `ad00d25`（无行为差异） | 7 文件 |
| 14:33 | 定向回归 16 文件 | **217 passed** |
| 14:34–14:55 | 全量 PG 矩阵（后台） | **2363 collected / 2355 passed / 8 skipped / 0 failed**（1226.13s） |
| 14:36 | 凭据扫描 / 契约 diff | `real_value_hits=0` / 0 行 |
| 14:56 | 变异 4 组 + 还原（sha256 逐字节一致） | **4/4 承重** |
| 15:00 | 最终树上复跑定向回归 16 文件（含 amend 后代码） | **217 passed**（155.55s） |

## 8. 边界与未做

- 未 push、未改 `main`、未 merge（审查后由 lead 合入）；
- `plane._sweep_offline` 仍不显式取锁（多 R 写由 ORM 按主键升序发射，实测升序；
  且全仓无「先写 R 再写 N」的路径，N↔R 无反向边）——本卡未改其行为，只保留了 BE6 的注释口径；
- `add_members` **不**加 R 预锁：它的隐式 `FOR KEY SHARE` 与所有写 R 事务兼容
  （这正是本卡的结构性收获），用例 `test_no_deadlock_add_members_vs_publish` 钉住这一点；
- 物理删除（`:purge`，`DELETE FROM fa_runtimes`）会取 `FOR UPDATE` 强度的锁，仍可能与
  批量插子行争用；`purge` 只接受 `pending`/`revoked`，不在本卡验收范围（INFO）；
- BE5/BE6 分支（未合入、按裁决其锁序工作作废）的用例文件直接引用
  `revocation_guard.lock_runtime_rows` / `lock_runtime_row`，本卡已删除这些名字。
  合入顺序上 **BE7 应替代 BE5/BE6 合入**；若将来要保留那两个分支的用例，
  需把断言改成 `guard_runtime_rows` / `guard_runtime_row`（语义一一对应）。
