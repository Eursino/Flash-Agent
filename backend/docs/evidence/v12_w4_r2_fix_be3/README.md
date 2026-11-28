# v1.2 W4-R2-FIX-BE3 证据包：TOCTOU 原子收口（`revoked` 终态条件 UPDATE / 行锁）

**卡片** `t_c8a27d8c` · **分支** `v1.2/w4-r2-fix-be3` · **基线** `bf2c2db`（backend origin/main，P1-1 + BE2 已合入）
**独立 worktree** `backend/flash-agent-backend/.worktrees/t_c8a27d8c`（未用主工作树；未 push，`main` 未动）
**输入**：`docs/code_review_report_v12_w4_r2_fix_be2_r1.md` §7 **MINOR-1**（终态闸是 check-then-write，注销 commit 与在途回执 commit 交错时仍可覆盖 `revoked`）

---

## 1. 根因（TOCTOU）

BE1/BE2 的终态闸是两步非原子动作：

```
T1(回执): SELECT status  -> 读到 'online'
T2(注销): UPDATE status='revoked'; COMMIT      <-- 落在窗口内
T1(回执): UPDATE status='online'/'degraded'; COMMIT   <-- 覆盖终态
```

心跳（P1-1）同样是 read-then-write；HELLO 与断连收尾也写 `status`，属同一类窗口。
`SELECT` 与 `UPDATE` 之间没有任何互斥，所以「已注销」不是数据库不变量。

## 2. 改动清单

| 文件 | 变更 |
|---|---|
| `console/services/revocation_guard.py`（新） | 终态写闸唯一实现：`lock_runtime_for_write` / `lock_node_for_write`（`SELECT ... FOR UPDATE` + `populate_existing`，锁持有到本事务 commit）；`update_device_status_if_not_revoked`（**条件 UPDATE** `WHERE status <> 'revoked'`，按 `rowcount` 判定）。 |
| `console/services/config_service.py` | `require_config_receipt_runtime` 改为委托 `lock_runtime_for_write` —— `mark_applying` / `mark_applied` / `mark_failed` 三个回执入口自动获得原子闸（不再各自 check-then-write）。 |
| `console/services/runtime_service.py` | Runtime/Node 心跳入口改用行锁闸；断连收尾 `mark_device_offline` 改用条件 UPDATE（`rowcount=0` → 忽略本次 offline 写，行已删时语义不变）。 |
| `console/control/handlers.py` | HELLO（Runtime/Node）改用行锁闸——HELLO 也是写 `status='online'` 的入口，同窗口一并收口。 |
| `tests/test_v12_w4_r2b3_toctou_atomic.py`（新） | 4 例：三条**真实两事务交错**探针（APPLIED / FAILED / HEARTBEAT）+ 条件 UPDATE rowcount 语义。 |

### 2.1 为什么行锁就够（两种提交次序都正确）

| 次序 | 行为 | 终态 |
|---|---|---|
| 注销先 commit | 回执的 `SELECT ... FOR UPDATE` 阻塞到注销提交，随后读到**已提交的 `revoked`** → `403 RUNTIME_REVOKED`，事务回滚、零写入 | `revoked` |
| 回执先持锁 | 注销的 `UPDATE` 阻塞到回执 commit，之后写入 `revoked`（注销是后发生的事务） | `revoked` |

关键点：`populate_existing=True` 让 `FOR UPDATE` 返回**锁下当前行**，不复用会话身份映射里的旧
`status`（否则仍是 check-then-write）。回执的其余列写入也在同一行锁内，commit 前无人能插入注销。

### 2.2 方言

v1.1 D1=A 起 PostgreSQL 是唯一发布后端（`console.db.dialect` 只注册 PG，`sqlite://` fail-closed），
卡面「PG/SQLite 双方言一致，注意 SQLite 写闸」在本仓收敛为**单一 PG 行锁语义**；条件 UPDATE 本身
双方言语义一致。本模块只用 SQLAlchemy 方言中立 API，无方言判断（`test_pg_only_runtime` 门禁绿）。

## 3. 先红 → 后绿（同一 PG 16.16 实例）

### 3.1 交错探针直读终态（`artifacts/baseline_status_probe.log` / `fix_status_probe.log`）

探针 `scripts/probe_baseline_status.py`：线程 A 在「闸后、flush 前」停住 → 主线程独立连接提交注销
→ 放行 A，直读终态。

| 场景（真实 status 变更） | 基线 `bf2c2db` | 修复树（本卡） |
|---|---|---|
| `CONFIG_APPLIED`（offline → online） | `status='online'`，`revoke_blocked=False` | `status='revoked'`，`revoke_blocked=True` |
| `CONFIG_FAILED`（online → degraded） | `status='degraded'`，`revoke_blocked=False` | `status='revoked'`，`revoke_blocked=True` |
| `HEARTBEAT`（online → degraded） | `status='degraded'`，`revoke_blocked=False` | `status='revoked'`，`revoke_blocked=True` |

> 探针刻意制造**真实 status 变更**：SQLAlchemy 只 UPDATE 变更列，若回执前后都是 `online`，
> 基线也不会把 `status` 写进 UPDATE，测到的只是「没被锁挡住」而非「终态被覆盖」。

### 3.2 新用例

- 基线（用例拷入 detached worktree）：**3 failed / 1 deselected**（`artifacts/baseline_toctou_tests.log`，
  失败于 `assert blocked is True` → 注销在窗口内提交成功）；`rowcount` 用例依赖本卡新模块故 base 模式跳过。
- 修复树：**4 passed**（`artifacts/fix_toctou_tests.log`）。

### 3.3 rowcount 语义

`test_conditional_status_update_rowcount_zero_on_revoked`：非 revoked 行条件 UPDATE 返回 `True`（写 offline）；
`revoked` 行返回 **`False`（rowcount=0）**，status 保持 `revoked` —— 断连收尾在「注销已生效」时**忽略**本次写。

## 4. 回归 / 矩阵 / 契约 / 凭据

| 证据项 | 数字 | 证据 |
|---|---|---|
| 定向回归（11 文件：BE1/BE2 用例、control protocol、last_good、健康接线、Node 遥测/TLS、http 配置闸、W2-7 协议、W4-FIX-BE + 本卡） | **208 passed / 0 failed**（57.67s） | `artifacts/regress_related.log` |
| **全量 PG 矩阵** | **2328 passed / 8 skipped / 0 failed**（1173.89s） | `artifacts/full_pg_matrix.log`、`artifacts/junit_full.xml` |
| 契约（路由/迁移/协议零 diff） | `git diff bf2c2db..HEAD -- migrations/ console/api/ shared/protocols/` **空**；`test_openapi_contract_sync.py` **2 passed** | `artifacts/diff_stat.log`、`artifacts/contract_sync.log` |
| 凭据真实值扫描 | `scanned files=1607 bytes=29509166 pattern_hits=6955 real_value_hits=0` | `artifacts/credential_scan.log` |
| 测试库版本 | PostgreSQL 16.16 (Debian 16.16-1.pgdg12+1) | `artifacts/pg_server_version.log` |

> **矩阵树 vs HEAD**：全量矩阵跑在代码提交 `97c2212`（`console/` 即最终代码）。此后仅新增
> 证据包与**新用例断言收紧**（§3.1 的真实 status 变更），`git diff 97c2212..HEAD -- console/
> shared/ migrations/` 为空；新用例在 HEAD 上重跑 **4 passed**、基线 **3 failed**、定向回归 **208 passed**。

## 5. 写入路径审计

`artifacts/write_path_audit.log`：所有写 `runtime.status` / `node.status` 的服务层路径 + 闸调用点。
本卡收口后：HELLO(Runtime/Node)、HEARTBEAT(Runtime/Node)、CONFIG_PREPARED/APPLIED/FAILED、断连收尾
全部走原子闸；注销本身（`fleet.revoke_runtime`）仍是 `revoked` 的唯一来源。

## 6. 范围外的同类残余窗口（如实记录，不在本卡）

以下也写 `status`，但**不是**本卡范围（心跳 + 配置回执；R1 报告只把回执/心跳列为 MINOR-1）：

| 路径 | 现状 | 说明 |
|---|---|---|
| `console/control/plane.py:244-258` 离线清扫 | 仍 read-then-write（只 SELECT `online/degraded` 再写 `offline`） | 周期清扫，不是设备在途回执；建议下一卡用条件 UPDATE 收口 |
| `console/api/routes/enroll.py:61/113` 注册 | read-then-write（`revoked` → 403/409） | 需要一次性注册令牌（注销事务同时作废令牌），窗口更窄；建议后续卡同口径行锁 |
| `console/api/routes/ops.py:281`、`fleet.py:1434` | 只读闸（deprovision / purge 前置判断） | 不写 `status`，不产生复活 |

## 7. 纪律与清理

- 未 push；`main`/`origin/main` 未动；只在 worktree 分支 `v1.2/w4-r2-fix-be3` 提交，`git add` 仅限本卡路径。
- 宿主机未起临时容器；PG 为测试服务器既有实例，用例自带独立 schema 并在 `finally` drop。
- 基线 worktree `/opt/data/profiles/backend_dev/cache/scratch/w4r2b3/wt-base`（detached `bf2c2db`）用后清理。
- 凭据：报告/日志零明文；扫描器只打印计数与路径；DSN 仅经子进程 env 注入。

## 8. 复跑

```bash
bash docs/evidence/v12_w4_r2_fix_be3/scripts/replay.sh base     # 基线：3 failed / 1 deselected
bash docs/evidence/v12_w4_r2_fix_be3/scripts/replay.sh fix      # 修复：4 passed
bash docs/evidence/v12_w4_r2_fix_be3/scripts/replay.sh regress  # 定向回归：208 passed
bash docs/evidence/v12_w4_r2_fix_be3/scripts/replay.sh matrix   # 全量 PG 矩阵
bash docs/evidence/v12_w4_r2_fix_be3/scripts/replay.sh scan     # 凭据：real_value_hits=0
```
