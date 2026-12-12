# v1.2 W4-R2-FIX-BE 证据包：P1-1 软注销被心跳覆盖 + 注销断连（连带 P2-1 已注销可达）

**卡片** `t_3b72b81b` · **分支** `v1.2/w4-r2-fix-be` · **基线** `main@45eb61d`（= `origin/main`）
**独立 worktree** `backend/flash-agent-backend/.worktrees/t_3b72b81b`（未用主工作树；未 push，`main` 未动）
**输入**：`docs/test_report_v12_integration_r2.md` §P1-1 / §P2-1（人类测试真实浏览器复现）
**设计口径**：`docs/design/v1.2/01_node_provisioning.md` §5（生命周期状态机）/§6.3（先注销再清理）

---

## 1. 根因（tester 已定位，本卡复核）

| 事实 | 位置 |
|---|---|
| `HELLO` 有 `if runtime.status == "revoked": raise ApiError(403, "RUNTIME_REVOKED")` | `console/control/handlers.py::_handle_hello` |
| **`record_heartbeat` 直接 `runtime.status = payload.status` 写库，不校验 `revoked`** | `console/services/runtime_service.py::record_heartbeat` |
| 注销只撤销凭证/注册令牌，**已建立的控制 WS 不关闭**；`authenticate_device` 只在握手校验 | `console/api/routes/fleet.py::revoke_runtime` + `console/api/routes/control.py` |

后果：`DELETE /runtimes/{id}` → `revoked` → 10–15s 内第一条心跳把 `status` 写回 `online`
（tester 抓到的 `fa_runtimes.updated_at` 时间线）→ `deprovision` 409 `RUNTIME_NOT_REVOKED` /
`purge`「online 不可删除」/ UI 隐藏两个入口 → **容量无法释放 + 被注销设备控制通道仍工作**。

## 2. 改动清单

| 文件 | 变更 |
|---|---|
| `console/services/runtime_service.py` | `record_heartbeat`：Runtime `revoked` → `ApiError(403, "RUNTIME_REVOKED")`，**在任何写库之前抛出**（终态不可复活）；Node 同口径 `NODE_REVOKED`（与 HELLO 一致） |
| `console/control/hub.py` | 新增 `CLOSE_CODE_REVOKED=4001`、`REVOKED_ERROR_CODES`、`async disconnect()`（摘连接 → 失败挂起命令 → 关 WS）、线程安全 `request_disconnect()`（`run_coroutine_threadsafe` 投递回控制连接所在 loop）；`register()` 捕获 loop；`handle_raw()` 收到 `RUNTIME_REVOKED/NODE_REVOKED/DEVICE_REVOKED` NACK 后**立即断连**（纵深防御） |
| `console/api/routes/fleet.py` | `revoke_runtime`：先 `db.commit()` 再 `hub.request_disconnect("runtime", id)` —— 断连收尾的 `mark_device_offline` 用独立会话读库，必须先看到已提交的 `revoked`；断连失败只记日志，不影响注销响应 |
| `tests/test_v12_w4_r2_revoked_heartbeat.py`（新） | 5 例证伪用例（见 §3） |

未改数据库迁移、未改路由签名 → OpenAPI 面零变更（§5）。

### 三处 revoked 校验口径（一致性）

| 入口 | 修复后行为 |
|---|---|
| `HELLO` | `403 RUNTIME_REVOKED` / `NODE_REVOKED`（既有） |
| `HEARTBEAT`（本卡） | `403 RUNTIME_REVOKED` / `NODE_REVOKED`，**零写库**（`status`/`last_seen_at` 都不动） |
| 控制通道**握手**（既有） | 凭证 `revoked` → `401 CREDENTIAL_REVOKED`；Runtime/Node `revoked` → `401 DEVICE_REVOKED` |
| 控制通道**已建立连接**（本卡） | 注销主动 `close(code=4001)`；漏掉投递时第一条 revoked NACK 也会立刻断连 |

## 3. 先红 → 后绿（PG 矩阵同一环境）

- **先红**：本卡用例拷进基线 worktree（`scratch/w4r2/wt-base`，detached `45eb61d`）→
  **3 failed / 2 passed**（`artifacts/baseline_new_tests.log`）：
  - `test_revoked_runtime_heartbeat_rejected_and_not_resurrected` → `AssertionError: assert 'online' == 'revoked'`（**心跳把注销写回 online**，P1-1 复现）；
  - `test_revoked_node_heartbeat_rejected_and_not_resurrected` → 同码（Node 同缺陷）；
  - `test_revoke_disconnects_live_control_ws_and_invalidates_credential` → `注销后控制连接仍在 Hub 里（基线 P1-1）`（真实 WSS 握手 → 注销 → 连接仍 `is_online`）。
  - 2 条通过的是**反向守卫**：HELLO 早已拒绝 revoked、revoked 的 deprovision/purge 本就可达（P2-1 后端闸门，不应被放宽）。
- **后绿**：本卡 HEAD **5 passed**（`artifacts/fix_new_tests.log`）。
- 覆盖：Runtime/Node 心跳拒绝且不写库；revoked NACK 后连接被断（纵深防御）；**真实 `TestClient` WSS**：握手 → HELLO → 注销 → 服务端关闭连接、Hub 无该设备、DB 仍 `revoked`（断连收尾不覆盖成 `offline`）、旧凭证 `CREDENTIAL_REVOKED/DEVICE_REVOKED`；P2-1：`include_revoked=true` / `status=revoked` / 详情 / `:deprovision` / `:purge` 全部可达，且 `online` 的 deprovision 仍 409 `RUNTIME_NOT_REVOKED`。

### 定向回归
`tests/test_control_protocol.py`、`test_governance_api.py`、`test_v12_w26_deprovision_purge.py`、
`test_v12_w24_runtime_registry.py`、`test_v111_d1b_list_excludes_revoked.py`、
`test_sec005_audit_before_after.py`、`test_openapi_contract_sync.py`、
`test_v12_w27_protocol_payload.py`、`test_n11_health_wiring.py`、`test_v12_n1_node_docker_tls.py`
→ **177 passed, 1 skipped, 0 failed**（`artifacts/regress_related.log`）。

## 4. 全量 PG 矩阵：0 failed

- 命令：`FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=… pytest -o addopts="" tests --junitxml=…`
  （`secret/pg.env` 只经子进程 env 注入，日志/本文件不含口令）
- 服务器：**PostgreSQL 16.16**（Debian 16.16-1.pgdg12+1，`artifacts/pg_server_version.log`）
- 结果：**2319 passed, 8 skipped, 0 failed**（1180.64s ≈ 19m40s；`artifacts/full_pg_matrix.log` / `artifacts/junit_full.xml`）
- 基线同环境为 2314 passed（本卡 +5 例新用例）；skip 集合与基线一致（历史同类环境性跳过）。

## 5. 契约重导（两副本同 sha）

- `scripts/export_openapi.py --output /opt/data/projects/flash-agent/docs/contracts/openapi.json --repo-output docs/contracts/openapi.json`
- 输出 **111 paths**；项目级副本与仓库副本 sha256 **同为 `712c9ef89a53411bcf7f4ea943d1450b99b25f6bc1f1b94cefdb3a573f8f219f`**，
  与重导前逐字节相同（本卡不新增/改路由，属预期）。

## 6. 凭据真实值扫描 0

- `docs/evidence/v12_w4_r2_fix_be/scripts/scan_credentials.py .`
- `scanned files=1573 bytes=28,740,450 pattern_hits=6528` **`real_value_hits=0`**（`artifacts/credential_scan.log`）
  （pattern 命中均为 `token`/`secret` 等键名/文档措辞；真实值命中必须为 0）

## 7. 环境与清理

- 全部测试在独立 worktree 跑；`main`（`32d42f4` 本地 / `origin/main` `45eb61d`）未动、未 push。
- 基线红 worktree：`/opt/data/profiles/backend_dev/cache/scratch/w4r2/wt-base`（detached `45eb61d`），仅用于先红证据。
- 宿主机未起任何临时容器；未触碰测试服务器。

## 8. 日志索引

| 文件 | 内容 |
|---|---|
| `artifacts/baseline_new_tests.log` | 基线 `45eb61d` 上新用例 3 failed / 2 passed（含 `assert 'online' == 'revoked'`） |
| `artifacts/fix_new_tests.log` | 本卡 5 passed |
| `artifacts/regress_related.log` | 定向回归 177 passed / 1 skipped |
| `artifacts/full_pg_matrix.log`、`artifacts/junit_full.xml` | 全量 PG 矩阵 2319 passed / 8 skipped / 0 failed |
| `artifacts/pg_server_version.log` | PostgreSQL 16.16 |
| `artifacts/credential_scan.log` | 凭据真实值命中 0 |
| `scripts/scan_credentials.py` | 扫描器（沿用 W3-fix 口径） |
| `scripts/replay.sh` | 复跑脚本（基线红 / 修复绿 / 全量矩阵） |
