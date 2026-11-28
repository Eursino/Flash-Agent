# v1.2 W4-R2-FIX-BE4 证据包：统一锁序 R→V 消死锁环 + 补用例覆盖

**卡片** `t_16cb8b97` · **分支** `v1.2/w4-r2-fix-be4` · **基线** `0e4e485`（分支 `v1.2/w4-r2-fix-be3`，**未合入 main**）
**独立 worktree** `/opt/data/profiles/backend_dev/cache/scratch/w4r2b4/wt`（未用主工作树；未 push，`main` 未动）
**输入**：`docs/code_review_report_v12_w4_r2_fix_be3_r1.md` §8 **MINOR-1**（BE3 行锁把回执锁序改成 R→V，与 `rollback_runtime` 的 V→R 成环，探针 A/B 确定性复现 `40P01`）与 **MINOR-2**（用例未覆盖 HELLO×2 / `populate_existing`，变异 m2/m4 只有审查侧探针能红）

---

## 1. 根因：锁序环

| 事务 | BE3 锁获取顺序 |
|---|---|
| 配置回执（`mark_applying` / `mark_applied` / `mark_failed`） | `FOR UPDATE fa_runtimes`（闸）→ `fa_config_versions`（`applied_at` / `_refresh_version_status`）= **R → V** |
| `rollback_runtime`（BE3 未改） | `mark_rolled_back` 先 flush 写 **V** → `set_desired` flush 写 **R** = **V → R** |

回执停在「闸后、flush 前」（已持 R）→ 回滚先写 V2 再阻塞在 R 上 → 放行回执 →
回执 flush 写 V2 与回滚成环 → PG 判定 `40P01 deadlock_detected`（回执被中止、回滚提交）。
基线 `bf2c2db` 两侧都是 V→R，无此环（审查报告 §5.2 A/B）。

## 2. 改动清单

| 文件 | 变更 |
|---|---|
| `console/services/revocation_guard.py` | 抽出 `lock_device_row`（**只取行锁**、不判 `revoked`、行不存在返回 `None`）+ 类型化包装 `lock_runtime_row`；`_lock_device_for_write` 复用同一实现（行为不变，仍带 `revoked` 403 闸）；模块文档新增「统一锁序 R→V」与**锁序图无环论证**。 |
| `console/services/config_service.py` | `rollback_runtime` 入口 `db.get(Runtime)` → `revocation_guard.lock_runtime_row(...)`：**先取 R 行锁再写 V**，与回执/心跳/HELLO 同向。只加锁、不加 `revoked` 闸 —— 回滚不写 `status`，注销后的回滚语义与错误码不变。 |
| `tests/test_v12_w4_r2b3_toctou_atomic.py` | 4 → **9 例**：新增 Runtime HELLO × 注销、Node HELLO × 注销、Node 心跳 × 注销、`populate_existing` 锁下重读、**回执 × 回滚零 40P01**（审查探针 A/B 的产品侧固化）。`_interleave_with_revoke` 泛化为可指定注销对象与「闸后停点」钩子。 |

**TOCTOU 终态保护（BE3 核心）零回退**：行锁 + `populate_existing` + 条件 UPDATE 一行未改，
`require_config_receipt_runtime` / 心跳 / HELLO / 断连收尾语义不变；`_lock_device_for_write`
只是把 SQL 语句搬进 `lock_device_row` 复用（`git diff` 可核）。

## 3. 锁序图（无环论证，`artifacts/lock_order_graph.log`）

| 资源对 | 边 | 证据 |
|---|---|---|
| R → V | 回执三入口（闸在 `ensure_assignment` 前）/ `rollback_runtime`（BE4 先取 R） | `config_service.py:1957/1983/2304`、`:2506` |
| R → A | 所有路径先锁/先写 R 再 `ensure_assignment` | 同上 + `runtime_service:295`、`handlers:110` |
| 单设备行 | Runtime 心跳 / Node 心跳 / Node HELLO / 断连收尾只写一个设备行 | `runtime_service:295/356/393/404`、`handlers:110/151` |
| N ↔ R | **无边**：全仓无同一事务既写 `fa_nodes` 又写 `fa_runtimes` | `lock_order_graph.log` §4（两个写点文件集不相交） |
| V → R 残余 | 仅 `publish_version`（对**新建**版本行 INSERT + desired 扇出）：新行在发布前不可能有回执对手，与 R 之间不存在「同一 V 行被两事务反向加锁」的对 | `config_service.py:833-856`（INFO，非本卡回归，历史既有） |

## 4. 先红 → 后绿（同一 PG 16.16 实例）

### 4.1 死锁探针 A/B（`artifacts/baseline_lockorder_tests.log` / `fix_tests.log`）

| 树 | 结果 |
|---|---|
| 基线 `0e4e485`（BE3，用例拷入 detached worktree） | **8 passed / 1 failed** —— `test_receipt_vs_rollback_keeps_unified_lock_order` 红：`回执 × 回滚成环（40P01）: {'receipt': 'OperationalError', 'rollback': 'committed'}` |
| 本卡 HEAD | **9 passed**（含锁序用例，零 40P01，回执与回滚都提交） |

### 4.2 MINOR-2 补齐的路径（变异可红，`artifacts/mutation.log`）

| 变异 | 改动 | 结果 |
|---|---|---|
| m1 | 去掉 `.execution_options(populate_existing=True)` | `test_guard_rereads_status_under_lock` **红** |
| m2 | Runtime HELLO 退回 `db.get` + 手写 revoked 判断 | `test_runtime_hello_vs_concurrent_revoke_keeps_terminal` **红** |
| m3 | Node HELLO 退回 `db.get` + 手写判断 | `test_node_hello_vs_concurrent_revoke_keeps_terminal` **红** |
| m4 | Node 心跳退回 `db.get` + 手写判断 | `test_node_heartbeat_vs_concurrent_revoke_keeps_terminal` **红** |
| m5 | `rollback_runtime` 去掉 R 行锁（回到 `db.get`） | `test_receipt_vs_rollback_keeps_unified_lock_order` **红**（40P01 回归复现） |

全部 `finally` 写回原文，`git status --short` 干净（日志逐行记录）。

## 5. 回归 / 矩阵 / 契约 / 凭据

| 证据项 | 数字 | 证据 |
|---|---|---|
| 定向回归（20 文件：BE1/BE2/BE3 用例、控制协议、灰度、回滚、OpenAPI 契约、SEC-005 门禁、PG-only 门禁、F1 焦点类） | **326 passed / 1 skipped / 0 failed**（237.53s） | `artifacts/regress_related.log` |
| **全量 PG 矩阵** | **2333 passed / 8 skipped / 0 failed**（1195.79s；junit `tests=2341 failures=0 errors=0 skipped=8`） | `artifacts/full_pg_matrix.log`、`artifacts/junit_full.xml` |
| 契约（`migrations/ console/api/ shared/protocols/`） | `git diff 0e4e485..HEAD` **0 行**；`test_openapi_contract_sync.py` **2 passed** | `artifacts/diff_stat.log` |
| 凭据真实值扫描 | `scanned files=1620 bytes=29893267 pattern_hits=7175 real_value_hits=0`（含本证据包日志） | `artifacts/credential_scan.log` |
| 测试库版本 | PostgreSQL 16.16 (Debian 16.16-1.pgdg12+1) | `artifacts/pg_server_version.log` |

> 8 条 skip 的构成（junit 逐条核对）：**7** 条依赖 `pg_dump/pg_restore`（本机无客户端工具，
> 与 BE3 同口径）+ **1** 条 `test_fs_guard` 的 64 位平台 `c_long/c_ulong` 符号位边界。
> 定向回归的 1 条 skip 同为 `pg_dump/pg_restore`（`test_sec005_audit_before_after.py:142`）。

## 6. 工程日志

| 时间 (UTC) | 动作 | 结果 |
|---|---|---|
| 10:33 | `kanban_show` + 读 `code_review_report_v12_w4_r2_fix_be3_r1.md` §5.2/§8（MINOR-1 锁序锚点、MINOR-2 覆盖缺口）；新建 worktree + 分支 `v1.2/w4-r2-fix-be4` @ `0e4e485` | 就位 |
| 10:35 | 独立探针复现（`mark_applied` 停在闸后 flush 前 × `rollback_runtime` 并发） | `receipt=OperationalError/40P01, rollback=committed, deadlocks=1`（与审查 A/B 一致） |
| 10:37 | 锁序审计：写 V 的路径（`mark_*` / `mark_rolled_back` / `_refresh_version_status` / `publish_version`）、写 R 的路径、Node/Runtime 双写事务 | 唯一环 = 回执 R→V × 回滚 V→R；N↔R 无边（`lock_order_graph.log`） |
| 10:38 | 修复：`revocation_guard.lock_device_row` + `lock_runtime_row`；`rollback_runtime` 先取 R | 探针 0 死锁（`deadlocks=0`） |
| 10:39 | 补用例 5 条（HELLO×2 / Node 心跳 / `populate_existing` / 回执×回滚锁序） | 本卡用例 **9 passed** |
| 10:41 | 检查点提交 `d25b12e`（3 文件，+364/−26） | 未 push |
| 10:42–11:03 | **全量 PG 矩阵**（`-m "not sqlite_only"`，期间不连库、不跑其它用例） | **2333 passed / 8 skipped / 0 failed**（1195.79s） |
| 11:05 | 基线 A/B（`0e4e485` detached worktree + 新用例拷入） | **8 passed / 1 failed**（锁序 40P01） |
| 11:06 | 修复树复跑本卡用例 | **9 passed** |
| 11:07 | 变异 5 组（m1…m5）逐个执行并写回原文 | 全部转红；`git status` 干净（`mutation.log`） |
| 11:10 | 定向回归 20 文件 | **326 passed / 1 skipped**（237.53s） |
| 11:12 | 契约 diff 0 行；凭据扫描 0 真实值；PG 版本 | 见 §5 |
| 11:14 | 报告落盘 + 基线 worktree 清理 | 见 §7 |

## 7. 纪律与清理

- 未 push；`main` / `origin/main` / `v1.2/w4-r2-fix-be3` 引用未动；只在 worktree 分支 `v1.2/w4-r2-fix-be4` 提交，`git add` 仅本卡路径。
- 基线 worktree `w4r2b4/wt-base`（detached `0e4e485`）用后 `git worktree remove --force` + `prune`。
- 宿主机未起临时容器；PG 为测试服务器既有实例，用例自带独立 `t_<hex>` schema 并在 `finally` drop。
- 凭据：日志/报告零明文（DSN 仅子进程 env）；扫描器只打印计数与路径。

## 7. 复跑

```bash
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh base     # 基线：8 passed / 1 failed（锁序 40P01）
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh fix      # 修复：9 passed
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh regress  # 定向回归：326 passed
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh matrix   # 全量 PG 矩阵（0 failed）
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh mutate   # 5 组变异全部转红
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh diff     # 契约路径 0 行
bash docs/evidence/v12_w4_r2_fix_be4/scripts/replay.sh scan     # 凭据：real_value_hits=0
```
