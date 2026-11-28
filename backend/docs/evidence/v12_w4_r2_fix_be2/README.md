# v1.2 W4-R2-FIX-BE2 证据包：MINOR-1 —— config 回执不得复活 `revoked` Runtime

**卡片** `t_016a0a85` · **分支** `v1.2/w4-r2-fix-be2` · **基线** `b0ff65a`（`v1.2/w4-r2-fix-be` HEAD，P1-1 修复评审 approved）
**独立 worktree** `/opt/data/profiles/backend_dev/cache/scratch/w4r2b2/wt`（未用主工作树；未 push，`main` 未动）
**输入**：`docs/code_review_report_v12_w4_r2_fix_be_r1.md` §4 MINOR-1（P1-1 修复后的同类终态覆盖缺口）

---

## 1. 根因（R1 报告已定位，本卡复核）

P1-1 只在 `record_heartbeat` / `_handle_hello` 加了 `revoked` 闸；配置回执路径仍是裸写：

| 回执 | 服务层写入点 | 基线行为 |
|---|---|---|
| `CONFIG_APPLIED` | `config_service.mark_applied`：`runtime.status = "online"` | revoked → **online** |
| `CONFIG_FAILED` | `config_service.mark_failed`：`runtime.status = "degraded"` | revoked → **degraded** |
| `CONFIG_PREPARED` | `config_service.mark_applying`：`assignment.reconcile_status = "applying"` | revoked 设备的对账账本被改写 |

`handle_inbound` 对 `ApiError` 返回 NACK 后 `_dispatch` 仍会 `commit`，因此**闸必须在任何赋值之前**，
否则异常被 handler 吞掉后，已发生的脏写仍会落库。

## 2. 改动清单

| 文件 | 变更 |
|---|---|
| `console/services/config_service.py` | 新增 `require_config_receipt_runtime(db, runtime_id)`：Runtime 不存在 → 404；`status == "revoked"` → `ApiError(403, "RUNTIME_REVOKED")`。`mark_applying` / `mark_applied` / `mark_failed` **入口第一行**调用它，早于任何赋值 / `db.add` / `flush`（与 HELLO/心跳同码同语义）。`mark_failed` 同时去掉函数尾部的二次 `db.get(Runtime)`（闸已保证对象存在）。 |
| `tests/test_v12_w4_r2b2_config_receipt_revoked.py`（新） | 5 例证伪用例（见 §3） |

未改数据库迁移、未改路由/协议 → OpenAPI 面零变更（§5）。这是**服务层不变量**，不是逐个 handler 自觉：
未来新增的配置回执入口只要走这三个函数就绕不过终态闸。

## 3. 先红 → 后绿（同一 PG 环境）

- **先红（基线 `b0ff65a`，新用例拷入 detached worktree）**：**4 failed / 1 passed**
  （`artifacts/baseline_new_tests.log`）——三条回执用例失败于 `未收到 NACK，已收到 ['ACK']`，
  服务层用例失败于 `DID NOT RAISE ApiError`；通过的 1 条是反向守卫（非 revoked 语义不变）。
- **基线复活性直读**（`artifacts/baseline_revival_probe.log`，脚本 `scripts/probe_baseline_revival.py`）：

  ```
  AFTER_CONFIG_APPLIED_STATUS= online
  AFTER_CONFIG_FAILED_STATUS= degraded
  AFTER_CONFIG_PREPARED_RECONCILE= applying
  ```

  即 MINOR-1 原症状：注销后一条在途配置回执把终态改回 online/degraded。
- **后绿（本卡 HEAD）**：**5 passed**（`artifacts/fix_new_tests.log`）。
  覆盖：
  - `CONFIG_APPLIED` → NACK `RUNTIME_REVOKED`、无 ACK、Hub 断连、Runtime 全列 + 对账账本**零变化**；
  - `CONFIG_FAILED` → 同上（不再 `degraded`）；
  - `CONFIG_PREPARED` → 同上（不再 `applying`）；
  - 服务层三入口直接调用 → 403 `RUNTIME_REVOKED` 且写库前抛出（含「revoked 优先于版本不存在」）；
  - 反向守卫：非 revoked Runtime 的 `mark_applied → online` / `mark_failed → degraded` 语义不变。

### 定向回归
`test_v12_w4_r2b2_config_receipt_revoked`、`test_v12_w4_r2_revoked_heartbeat`、`test_config_center`、
`test_review_r2_fixes`、`test_aud004_005_review_r1_fixes`、`test_audit_aud004_005`、`test_n11_health_wiring`、
`test_def003_last_good_probe`、`test_def001_rollback_body`、`test_def006r_rollback_operation`、
`test_def013_fleet_config_status`、`test_minor04_last_good_preflight`、`test_info06_noop_rollback`
→ **60 passed / 0 failed**（`artifacts/regress_related.log`）。

## 4. 全量 PG 矩阵：0 failed

- 命令：`FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=… pytest -o addopts="" -m "not sqlite_only" tests --junitxml=…`
  （`secret/pg.env` 只经子进程 env 注入，日志/证据不含口令）
- 服务器：**PostgreSQL 16.16**（`artifacts/pg_server_version.log`）
- 结果：**2324 passed, 8 skipped, 0 failed**（1175.19s ≈ 19m35s；`artifacts/full_pg_matrix.log` / `artifacts/junit_full.xml`）
- 基线 `b0ff65a` 为 2319 passed（本卡 +5 例新用例）；8 skip 均为环境性（本机无 `pg_dump/pg_restore`
  等 client tools），与历史同类环境一致。

## 5. 契约

- `git diff b0ff65a..HEAD -- migrations/ console/api/ shared/protocols/` **为空** → 无新路由/迁移。
- 全量矩阵内 `tests/test_openapi_contract_sync.py` 通过；单跑再确认 **2 passed**（追加于 `artifacts/fix_new_tests.log`）。

## 6. 控制面写 `runtime.status` 全量复核

`artifacts/write_path_audit.log` 列出全部写入点与保护：HELLO（403）、heartbeat（P1-1，403）、
config 三回执（本卡，403）、断连收尾（`status != revoked`）、离线清扫（只碰 online/degraded）、
注册/重新注册（409/403）、注销本身（写 revoked）。**无未受保护的终态覆盖路径。**

## 7. 凭据真实值扫描 0

`scripts/scan_credentials.py .`（沿用 SEC-PRE-1/W3-fix 口径：secret/*.env 真实值全文匹配）
→ `scanned files=1587 bytes=29110206 pattern_hits=…` **`real_value_hits=0`**（`artifacts/credential_scan.log`）。

## 8. 纪律与清理

- 只在独立 worktree 编辑；`git add --` 仅本卡两个路径；未 push、未改 `main`。
- 基线红使用 detached worktree `scratch/w4r2b2/wt-base@b0ff65a`，仅拷入用例与探针，未提交。
- 宿主机未起任何临时容器；PG 为测试服务器既有实例（用例自带独立 schema，`finally` drop）。
