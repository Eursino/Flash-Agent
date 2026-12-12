# 工程日志 —— v1.3 BE-RETIRE-DELETE-FIX2：闸记忆键事务化（R2 §6 MINOR-5）

- **任务**：`t_d8ea46f8`（[v1.3][BE-RETIRE-DELETE-FIX2] 锁记忆键事务化微修）
- **分支 / 基线**：`v1.3/retire-delete-fix2` @ `bd6bc94`（R2 审查通过点），独立 worktree
  `/opt/data/projects/flash-agent/.worktrees/t_d8ea46f8`；未 push、main 未动（`32d42f4`）。
- **数据库**：测试服务器真实 PostgreSQL 16.16（`FA_TEST_PG_URL` 来自 `secret/pg.env`，
  只进子进程 env，不落盘、不进日志）。
- **范围**：微卡，只修 R2 §6 MINOR-5，**不扩大**：产品代码只改一个函数 + 其旁的一个记忆取用
  助手；无 schema、无路由、无审计动作、无状态机改动。

## 1. 缺陷与根因

R2 审查报告 `docs/code_review_report_v13_retire_delete_be_r2.md` §6 MINOR-5：

- `_gate_desired_version` 的「同一事务只取一次版本行锁」记忆存在 `Session.info`
  （`_DESIRED_VERSION_GATES = "_config_version_desired_gates"`，一把平铺 `set`）。
- `Session.info` 与 **Session** 同寿命：`commit()` / `rollback()` 都不清空。
- 于是「同一个 Session 跨事务复用」且调用方**持有 `ConfigVersion` 对象**
  （`expire_on_commit=False`，`console/db/base.py`）时，第二次 `set_desired` 命中记忆
  ⇒ 跳过版本行锁，`db.get` 返回身份映射里**陈旧**的 `status='published'` ⇒ 下发可以指向
  已被并发退役的版本。现网 7 处调用点全部单事务 ⇒ 不可达，但注释与实现不符，属正确性硬化。

## 2. 修复

`console/services/config_service.py`

| 位置 | 改动 |
|---|---|
| `_desired_gate_memo(db)`（新增） | 记忆键从「Session 上的一把平铺 set」改为**最内层事务实例**（`get_nested_transaction() or get_transaction()`），值 `(SessionTransaction, set[version_id])`；事务对象换代（提交/回滚/savepoint 换代）⇒ 旧记忆自动作废；未开事务返回 `None`（无事务 ⇒ 不可能持有行锁） |
| `_gate_desired_version(db, version_id)` | 用 `_desired_gate_memo` 取记忆；命中只在**同一事务**内生效；`rowcount>0` 时把 version 记到当前事务的记忆里（UPDATE 前未开事务的边角补挂） |

**语义不变**：取锁语句、锁强度（条件 UPDATE ⇒ `FOR NO KEY UPDATE`）、`rowcount=0` ⇒ 409
`VERSION_NOT_PUBLISHED` 的口径、单事务扇出只取一次锁的行为**全部不变**；变的只是记忆的
生命周期口径（Session → 事务）。**0 条新增 SQL、0 个新增取锁点**。

## 3. 证伪（基线红 → 修复绿）

新增 3 条确定性用例（`tests/test_v13_retire_guard_atomic.py`）：

| 用例 | 口径 | 基线 `bd6bc94` | 修复后 |
|---|---|---|---|
| `test_same_session_cross_transaction_regates_after_retire` | 同 Session 事务 1 下发 + 持有对象 → 外部清引用 + 退役 → 同 Session 事务 2 再下发 | **红**：`DID NOT RAISE ApiError`（凭陈旧记忆放行） | **绿**：409 `VERSION_NOT_PUBLISHED` |
| `test_same_transaction_fanout_takes_version_lock_once` | 同一事务 2 台下发 ⇒ 取锁 UPDATE 只 1 条（现网口径不回归） | 绿（1 条） | 绿（1 条） |
| `test_rollback_invalidates_gate_memo` | 回滚同样作废记忆 ⇒ 重新取锁（2 条 UPDATE） | **红**：平铺 set 跨回滚残留 ⇒ 只 1 条 | **绿**：2 条 |

终态取证（同一时序的独立探针 `test_zz_minor5_state_probe.py`，不入库）：

```
基线  PROBE MINOR-5 cross-txn {'held_object_status': 'published',
      'second_txn': 'PASSED（未抛异常：下发成功）',
      'version_status': 'retired', 'runtime_desired': '<该版本 id>'}      ← 不变式破坏
修复  PROBE MINOR-5 cross-txn {'held_object_status': 'published',
      'second_txn': 'REJECTED VERSION_NOT_PUBLISHED: 只能下发已发布版本',
      'version_status': 'retired', 'runtime_desired': None}               ← 零写入
```

## 4. 门禁数字

| 门禁 | 结果 | 证据 |
|---|---|---|
| 证伪 | 基线 **2 failed**（`DID NOT RAISE` + 回滚后未重新取锁）/ 1 passed；终态 `retired` 且 `desired==version`；修复 **7 passed** | `baseline_minor5_red.log`、`baseline_minor5_state.log`、`fix_minor5_state.log`、`fix_minor5_targeted.log` |
| 定向回归 | `tests/test_v13_retire_guard_atomic.py` **7 passed**（并发 M3 两组 + 锁序 + 守卫口径 + 本卡 3 条） | `fix_minor5_targeted.log` |
| 全量 PG 矩阵 | `-m "not sqlite_only"` **2504 passed, 8 skipped, 0 failed**（junit：tests=2512 errors=0 failures=0，21m37s） | `postgres_matrix.log` / `postgres_matrix.xml` |
| 锁序探针（无新增环） | `test_v12_w4_r2b7_conditional_update.py -k "no_deadlock or no_select_for_update"` **17 passed**，0 个 `40P01`；本卡 diff 无新增 SQL/取锁点 ⇒ 锁序图不变 | `lock_order.log` |
| 契约 | `docs/contracts/openapi.json` md5 `9ac54d25cb1dde8aaa26be6beb2fe98d`，仓库副本 == 项目级副本（无 schema/路由变更 ⇒ 未重导出） | `contract_md5.log` |
| 凭据 | `real_value_hits=0` `verdict=CLEAN` | `credential_scan.log` |

## 5. 边界与残留

- **只修记忆键**：没有改动 `_lock_config_version` / 退役侧原子化 / `publish_delivery` 口径 /
  文案；`console/` 仍无 `SELECT ... FOR UPDATE`（结构门禁绿）。
- **savepoint 语义**：最内层事务做键；savepoint 回滚会释放其内新取的行锁，键随之换代 ⇒
  重新取锁（安全方向）；savepoint 释放后回到外层事务键，若锁已在更外层取得则可能多一次
  幂等有锁 UPDATE（无副作用，`SET status = status`）。现网无 savepoint 调用路径。
- **I3（R2 INFO）**：「`rowcount>0` 分支多一次 `_reload_version` SELECT」未在本卡处理（纯性能，
  审查标注可忽略），微卡禁扩大。
- 基线 worktree（`/opt/data/profiles/backend_dev/cache/scratch/minor5_baseline`）为 detached
  临时树，取证后已删除；未创建任何宿主机容器。
