# 证据包：v1.3 BE-RETIRE-DELETE 审查 4 MINOR 修复（t_87e06ba9）

上游审查 `t_b954a8c0`（approved，0B/0MAJOR/4MINOR，报告
`docs/code_review_report_v13_retire_delete_be_r1.md`）。本卡只修这 4 条 MINOR，不重做主链路。

- **分支**：`v1.3/retire-delete-fix`，worktree
  `/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_87e06ba9`
- **基线**：`e4f664a`（`v1.3/retire-delete` HEAD）—— 基线复跑用 detached worktree
  `backend/flash-agent-backend/scratch/v13fix_base`（用后清理）
- **提交**：`91d8adc`（代码 + 用例 + 契约）/ 证据包提交（本目录 + 工程日志）
- **数据库**：测试服务器真实 PostgreSQL 16.16，`FA_TEST_PG_URL` 只进子进程 env
- **解释器**：主仓 `.venv`（Python 3.13.5），`PYTHONPATH=<worktree>`

**结论**：4 条 MINOR 全部修净并**证伪**（同一份用例基线红 → 修复绿：M3 两条并发探针、
M4 跨组文案、M1 契约、M2 文案）；定向回归 131 passed；全量 PG 矩阵
**2502 passed / 8 skipped / 0 failed**（2510 collected，1313.94s，junit `errors=0 failures=0`）；
契约两副本 md5 `9ac54d25cb1dde8aaa26be6beb2fe98d`；凭据真实值命中 `0`。

---

## 1. 修复点 ↔ 证据

| MINOR | 修法 | 证伪（基线红） | 修复绿 |
|---|---|---|---|
| **M3** 退役守卫 check-then-act | 退役侧 `_lock_config_version`（条件 UPDATE 触锁 `FOR NO KEY UPDATE` + 锁下重读引用）+ 下发侧 `set_desired` 的 `_gate_desired_version`（同一条版本行锁串行，`rowcount=0` ⇒ 409 零写入） | `baseline_m3_atomic.log`：2 failed（终态 `retired` **且** `desired==version`） | `fix_m3_atomic.log`：4 passed |
| **M4** 跨组直发误标「待灰度下发」 | `publish_delivery` 从「按版本全局查活跃灰度」改为「按目标 Runtime 逐台对照 `dispatch_confinement`」 | `baseline_m124.log`：`mode=canary / confirmed=0 / pending=1` | `fix_m124.log`：`mode=direct / 1 / 0`「影响 1 个 Runtime」 |
| **M1** 契约/DELETE docstring 过时 | `config_m2.py` DELETE docstring → 方案甲（历史灰度保留审计、不锁死实体；`ON DELETE SET NULL`） | 同上：契约仍写「被任何灰度流水引用」 | 同上：live + 两份副本均为方案甲 |
| **M2** `TEMPLATE_IN_USE` 文案 | message + `details.guidance` 指向「先退役 → 删除 → 删尽后删模板」 | 同上：旧文案「不允许删除…改用其他模板」、无 guidance | 同上：新文案 + guidance |

## 2. 门禁数字

| 项 | 结果 | 文件 |
|---|---|---|
| 基线 M3 并发证伪 | **2 failed / 2 passed**（红的正是两条竞态） | `baseline_m3_atomic.log` |
| 基线 M1/M2/M4 证伪 | **3 failed / 19 deselected** | `baseline_m124.log` |
| 修复后 M3 | **4 passed** | `fix_m3_atomic.log` |
| 修复后 v13 用例集 | **22 passed** | `fix_m124.log` |
| 定向回归（12 文件） | **131 passed / 0 failed**（171.60s） | `directed_regression.log` / `.xml` |
| 全量 PG 矩阵 | 见 `postgres_matrix.log`（junit `postgres_matrix.xml`） | — |
| 契约 md5（两副本） | `9ac54d25cb1dde8aaa26be6beb2fe98d` ×2 | `contract_md5.log` |
| 凭据真实值 | `secret_needles=6 scanned_files=17 real_value_hits=0` `verdict=CLEAN` | `credential_scan.log` |

## 3. 文件索引

| 文件 | 内容 |
|---|---|
| `baseline_m3_atomic.log` | `tests/test_v13_retire_guard_atomic.py` @ 基线 `e4f664a`（M3 红） |
| `baseline_m124.log` | `tests/test_v13_retire_delete.py -k "cross_group or template_in_use_points or contract_describes"` @ 基线（M1/M2/M4 红） |
| `fix_m3_atomic.log` | 同一文件 @ `91d8adc`（4 passed，含 PROBE 行） |
| `fix_m124.log` | 同一批用例 @ `91d8adc`（22 passed，含 PROBE 行） |
| `directed_regression.log` / `.xml` | 12 个受影响文件定向回归（131 passed） |
| `postgres_matrix.log` / `.xml` | 全量 PG 矩阵（`-m "not sqlite_only"`） |
| `contract_md5.log` | 仓库副本与项目级副本 md5（同一行两份） |
| `credential_scan.log` | 凭据扫描（只打印 `文件:行号`） |
| `scripts/credential_scan.py` | 扫描器（`secret/*.env` 真值 needle） |

## 4. 复现命令

```bash
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd /opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_87e06ba9
PYTHONPATH=$PWD .venv/bin/python -m pytest -o addopts="" -q -s tests/test_v13_retire_guard_atomic.py
PYTHONPATH=$PWD .venv/bin/python -m pytest -o addopts="" -q -s \
  tests/test_v13_retire_delete.py -k "cross_group or template_in_use_points or contract_describes"
# 全量矩阵
PYTHONPATH=$PWD JUNIT_DIR=$PWD/docs/evidence/v13_retire_delete_fix \
  PYTHON=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  bash scripts/test_matrix.sh postgres
```

## 5. 边界

- **产品代码只碰 4 处语义**：退役取锁顺序、下发版本闸、B3 口径判定、两处文案；状态机
  （`VERSION_LIFECYCLE_TRANSITIONS`）、blocker 集合（`version_delete_blockers` /
  `version_retire_blockers`）、审计动作与 `after=NO_POST_VALUE` 口径**零改动**。
- **锁强度**：用条件 UPDATE（`FOR NO KEY UPDATE`），与子表外键的 `FOR KEY SHARE` 兼容；
  `console/` 仍无 `SELECT ... FOR UPDATE`（`test_no_select_for_update_in_console` 在定向
  回归里绿），退役事务不取 Runtime 行锁 ⇒ 不新增 R↔V 环。
- **契约的项目级副本**（`/opt/data/projects/flash-agent/docs/contracts/openapi.json`）是并行卡
  共享文件；本卡导出时与仓库副本同 md5，合入 main 后建议再导出一次。
- **M3 剩余同族**（`create_canary` 与新版本发布同窗口的「无活跃灰度」判定）未在本卡展开：
  它不产生「退役版本被 desired 引用」这类状态不变式破坏，且 `guard_publish_targets` 已挡
  「向灰度成员发布另一版本」；如需同样收口建议单开卡。
