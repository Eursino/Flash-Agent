# v1.2 W4-R2-FIX-BE7 证据包：revoked 终态保护改条件 UPDATE（去 FOR UPDATE，结构消环）

- **分支**：`v1.2/w4-r2-fix-be7`（基于 `3cdbca3` = `origin/main`；未 push、未动 main）
- **提交**：`ad00d25` 代码 + 用例；证据包 + 工程日志见证据提交
- **上游输入**：`docs/code_review_report_v12_w4_r2_fix_be6_r1.md`（MAJOR-1 隐式 FK 环 + P1–P11）、
  `docs/evidence_v12_w4_r2_fix_be6_r1/probe_multir.py`
- **取证环境**：真实 PostgreSQL **16.16**（测试服务器 192.168.112.55，每用例独立 `t_<hex>` schema），
  主仓 venv 解释器 + `PYTHONPATH=<worktree>`（worktree 无 `.venv`）
- **结论**：**22/22 新用例绿**（基线 3 棵树分别 7/9/7 红）、**定向回归 217 passed**、
  **全量 PG 矩阵 2355 passed / 8 skipped / 0 failed**、变异 **4/4 承重**、契约 **0 行**、
  凭据 `real_value_hits=0`

---

## 1. 一句话

BE3–BE6 的 `SELECT ... FOR UPDATE` 行锁路线有一个**显式锁序穷举不到的锁源**：子表外键检查对
父行取的隐式 `FOR KEY SHARE` 与 `FOR UPDATE` 冲突，取得顺序由子行 uuid4 主键决定。
本卡把「闸」改成**条件 UPDATE**（`UPDATE ... WHERE id=? AND status<>'revoked'`）——
锁强度降为 `FOR NO KEY UPDATE`，与 `FOR KEY SHARE` **互不冲突** ⇒ `fa_runtimes` 上的
R↔R 等待边**结构上不存在**；跨表边靠「R（升序）→ A/V/N」的单一全序无环。

## 2. 承重探针（`logs/probe_fix.log` / `logs/probe_base_*.log`）

| # | 探针 | 3cdbca3 | 0555d27 | d16c52d | **BE7** |
|---|---|---|---|---|---|
| L1 | 闸持有行锁**不阻塞**子表插入的 `FOR KEY SHARE` | ❌ 阻塞 | ❌ 阻塞 | ❌ 阻塞 | ✅ 不阻塞 |
| S1 | `console/` 无 `with_for_update` | ❌ 有 | ❌ 有 | ❌ 有 | ✅ 0 处 |
| S2 | 发布第一笔 DML = 对 `fa_runtimes` 的升序行写锁；A/V 在其后 | ❌ | ✅ | ✅ | ✅ |
| S3 | 心跳写 status 的语句带 `status != 'revoked'` 谓词 | ❌ 无条件覆盖 | ❌ | ❌ | ✅ |
| D1 | `create_canary` × `publish_version`（Q1） | ✅ | ❌ 40P01 | ✅ | ✅ |
| D2 | `batch_publish` × `publish_version`（Q1） | ✅ | ❌ 40P01 | ✅ | ✅ |
| D3 | `_expand_next_batch` × `publish_version`（Q2） | ✅ | ❌ 40P01 | ✅ | ✅ |
| D4 | `publish_version` × `publish_version` | ✅ | ✅ | ✅ | ✅ |
| D5 | `mark_applied` × `publish_version`（P4/P9） | ❌ 40P01 | ❌ 40P01 | ❌ 40P01 | ✅ |
| D5b | 旧版本迟到回执 × 发布新版（P10） | ❌ 40P01 | ✅ | ✅ | ✅ |
| D6 | `set_desired` × 回执（P11） | ✅ | ✅ | ✅ | ✅ |
| D7 | `mark_applied` × `rollback_runtime`（P1） | ✅ | ✅ | ✅ | ✅ |
| D7b | `mark_failed` × 回滚（P2） | ✅ | ✅ | ✅ | ✅ |
| D7c | 回滚 × 回滚（P3） | ✅ | ✅ | ✅ | ✅ |
| D8 | 回执 × 回执（同台） | ✅ | ✅ | ✅ | ✅ |
| D9 | `publish_version` × 心跳 | ❌ 40P01 | ✅ | ✅ | ✅ |
| D10 | **`add_members` × `publish_version`（Q1-FK / MAJOR-1）** | ✅ | ❌ 40P01 | ❌ 40P01 | ✅ |
| D11 | **`add_members` × `batch_publish`（隐式 FK）** | ✅ | ✅ | ❌ 40P01 | ✅ |
| D12 | `add_members` × 回执（隐式 FK） | ✅ | ✅ | ✅ | ✅ |
| D13 | 三路并发 create + publish + batch | ✅ | ✅ | ✅ | ✅ |

- `✅` = `deadlocks == []`；`❌` = 确定性 `40P01`（日志里有 `DeadlockDetected` + `while locking
  tuple ... in relation "fa_runtimes"`）。
- **死锁出现次数合计**（16 条并发探针）：`3cdbca3` **6** / `0555d27` **8** / `d16c52d` **4** /
  **BE7 0**。
- 探针只用公开服务入口 + `after_cursor_execute` 停点，**同一文件可在基线树上跑**
  （`_Parker` 支持 `hook` / `dml` / `lock` 三种停点，`lock` 兼容基线的 `SELECT ... FOR UPDATE`）。

## 3. TOCTOU 零回退（`tests/test_v12_w4_r2b3_toctou_atomic.py` 原样未改，9 passed）

| 交错 | 修复（条件 UPDATE）语义 |
|---|---|
| 注销**先**提交 | 本事务的条件 UPDATE 在 READ COMMITTED 下重判 WHERE → `rowcount=0` → 403 `RUNTIME_REVOKED`，异常冒泡 → 回滚 → **零写入**（对账账本 / `applied_at` 均不变） |
| 本事务**先**提交 | 条件 UPDATE 已持有该行写锁到 commit，注销的 UPDATE 阻塞，随后覆盖为 `revoked` —— 终态仍由注销赢得 |

新增用例 `test_receipt_after_revoke_commits_is_rejected_with_zero_writes` 断言
「403 + 对账账本快照不变 + 版本 `applied_at` 不变」；
`test_heartbeat_and_hello_after_revoke_are_rejected` 断言心跳 / HELLO 同口径。

## 4. 门禁数字

| 项 | 结果 |
|---|---|
| 新用例 | **22 passed**（基线 3cdbca3 = 7F/15P，0555d27 = 9F/13P，d16c52d = 7F/15P） |
| 定向回归（16 文件） | **217 passed / 0 failed**（153.95s） |
| 全量 PG 矩阵 | **2363 collected / 2355 passed / 8 skipped / 0 failed**（1226.13s，`logs/matrix_full.log` + `logs/junit_full.xml`） |
| 契约 | `git diff 3cdbca3 HEAD -- migrations/ console/api/ shared/protocols/` = **0 行** |
| 凭据 | `real_value_hits=0`（1635 文件 / 30,275,320 B，`logs/credential_scan.log`） |
| 变异 | **4/4 承重**（`logs/mutation.log`） |

## 5. 文件清单

```
logs/probe_fix.log                # 修复树 22 passed（含 16 条 PROBE 行）
logs/probe_base_3cdbca3.log       # 卡面基线（BE4 头）7F/15P
logs/probe_base_0555d27.log       # BE5 头 9F/13P
logs/probe_base_d16c52d.log       # BE6 头（被放弃的路线）7F/15P
logs/probe_fk_*.log               # FK 环探针单跑（定位 MAJOR-1 复现）
logs/regress_related.log          # 定向回归 217 passed
logs/matrix_full.log              # 全量 PG 矩阵
logs/junit_full.xml               # 矩阵 junit
logs/credential_scan.log          # real_value_hits=0
logs/mutation.log                 # 变异 4/4
scripts/mutate_probe.py           # 变异脚本（逐字节还原 + sha256 校验）
scripts/scan_credentials.py       # 凭据扫描（复用 BE4 版）
```
