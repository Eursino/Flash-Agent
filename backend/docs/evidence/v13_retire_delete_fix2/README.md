# v1.3 BE-RETIRE-DELETE-FIX2 证据包（R2 §6 MINOR-5：闸记忆键事务化）

- **任务**：`t_d8ea46f8`
- **分支 / 基线**：`v1.3/retire-delete-fix2` @ `bd6bc94`（独立 worktree `.worktrees/t_d8ea46f8`）
- **数据库**：测试服务器真实 PostgreSQL 16.16，`FA_TEST_PG_URL` 只进子进程 env
- **范围**：微卡 —— 只修「`_gate_desired_version` 的锁记忆键是 Session 生命周期」这一条，
  无 schema / 路由 / 审计 / 状态机改动

## 1. 一句话结论

记忆键从 `Session.info` 上的**平铺 set**改为**最内层事务实例** ⇒ 提交/回滚后事务对象换代、
记忆自动作废，同 Session 跨事务必定重新取锁；单事务扇出仍只取一次锁（行为不变）。

| 门禁 | 数字 |
|---|---|
| 证伪（基线 → 修复） | 基线 **2 failed / 1 passed** → 修复 **7 passed**（`test_v13_retire_guard_atomic.py`） |
| 全量 PG 矩阵 | **2504 passed, 8 skipped, 0 failed**（junit tests=2512 errors=0 failures=0，21m37s） |
| 锁序探针（无新增环） | **17 passed**（`no_deadlock*` + `test_no_select_for_update_in_console`），0 个 `40P01` |
| 契约 md5（两副本） | `9ac54d25cb1dde8aaa26be6beb2fe98d` ×2（无 schema/路由变更，未重导出） |
| 凭据真实值 | `real_value_hits=0` `verdict=CLEAN` |

> **矩阵树状态说明**：全量矩阵在**产品代码与本提交完全相同**的树上跑（18:23–18:47），当时
> 回归用例为 2 条；第 3 条（`test_rollback_invalidates_gate_memo`）在矩阵之后补充，只在定向
> 运行里验证（`fix_minor5_targeted.log`：7 passed，含该条绿），产品代码零改动。

## 2. 证伪链

| 证据 | 内容 |
|---|---|
| `baseline_minor5_red.log` | 基线 `bd6bc94` 跑本卡 3 条回归：**2 failed / 1 passed**。跨事务用例 `DID NOT RAISE ApiError`；回滚用例 `回滚后必须重新取锁（应为 2 条）` 只数到 1 条；单事务扇出用例 1 条 UPDATE（绿） |
| `baseline_minor5_state.log` | 独立探针 @ 基线：`second_txn='PASSED（未抛异常：下发成功）'`，终态 `version_status='retired'` **且** `runtime_desired=<该版本>`（不变式破坏，现网不可达但形态确凿） |
| `fix_minor5_state.log` | 同一探针 @ 修复：`REJECTED VERSION_NOT_PUBLISHED: 只能下发已发布版本`，终态 `runtime_desired=None`（零写入） |
| `fix_minor5_targeted.log` | 修复侧定向：7 passed；`PROBE MINOR-5 fan-out` 只有 1 条取锁 UPDATE；`PROBE MINOR-5 rollback` 2 条 |
| `test_zz_minor5_state_probe.py` | 终态取证探针脚本（**不入库、不被 pytest 收集**，放在本证据目录仅作留档） |

## 3. 文件索引

| 文件 | 内容 |
|---|---|
| `baseline_minor5_red.log` | 基线 @ `bd6bc94`：3 条回归 2 failed（`--tb=line`） |
| `baseline_minor5_state.log` | 基线终态探针（`-s`，含 PROBE 行） |
| `fix_minor5_state.log` | 修复终态探针（`-s`，含 PROBE 行） |
| `fix_minor5_targeted.log` | `tests/test_v13_retire_guard_atomic.py` @ 修复：7 passed |
| `lock_order.log` | 锁序/死锁回归：`test_v12_w4_r2b7_conditional_update.py -k "no_deadlock or no_select_for_update"` 17 passed |
| `postgres_matrix.log` / `.xml` | 全量 PG 矩阵（`-m "not sqlite_only"`） |
| `contract_md5.log` | 仓库副本与项目级副本 md5（同一值两份） |
| `credential_scan.log` | 凭据扫描（只打印 `文件:行号`） |
| `scripts/credential_scan.py` | 扫描器（`secret/*.env` 真值 needle；`FA_WORKTREE` 可覆盖目标树） |

## 4. 复现命令

```bash
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd /opt/data/projects/flash-agent/.worktrees/t_d8ea46f8
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python -m pytest \
  -o addopts="" -s tests/test_v13_retire_guard_atomic.py
# 全量矩阵
PYTHONPATH=$PWD JUNIT_DIR=$PWD/docs/evidence/v13_retire_delete_fix2 \
  PYTHON=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  bash scripts/test_matrix.sh postgres
# 契约 / 凭据
md5sum docs/contracts/openapi.json /opt/data/projects/flash-agent/docs/contracts/openapi.json
PYTHONPATH= /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v13_retire_delete_fix2/scripts/credential_scan.py
```

## 5. 边界

- **产品代码只动 1 个函数 + 1 个记忆助手**：取锁语句、锁强度（`FOR NO KEY UPDATE` 经条件
  UPDATE）、`rowcount=0 ⇒ 409 VERSION_NOT_PUBLISHED`、单事务扇出只取一次锁的口径**零改动**；
  **0 条新增 SQL、0 个新增取锁点** ⇒ 锁序图不变。
- **savepoint**：键取最内层事务；savepoint 回滚释放其内新取的行锁 ⇒ 键换代、重新取锁（安全
  方向）；savepoint 释放回外层后可能多一次幂等有锁 UPDATE（`SET status = status`，无副作用）。
  现网无 savepoint 调用路径。
- **I3（R2 INFO）**：`rowcount>0` 分支的 `_reload_version` 多一次 SELECT 未处理（纯性能，
  审查标注可忽略；微卡禁扩大）。
