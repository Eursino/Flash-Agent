# 工程日志 · v1.2 W4-R2-FIX-BE P1-1 软注销被心跳覆盖 + 注销主动断连（2026-11-28）

> 卡片：`t_3b72b81b` · 分支 `v1.2/w4-r2-fix-be` · 基线 `main@45eb61d`（= `origin/main`）
> 代码+用例 commit：`40939fc`；证据包 commit：本文件所在 commit（未 push、`main` 未动）
> 相关文档：`docs/evidence/v12_w4_r2_fix_be/README.md`（先红后绿 / 全量矩阵 / 契约 / 凭据扫描）
> 输入缺陷：`docs/test_report_v12_integration_r2.md` §P1-1（真实浏览器复现）、§P2-1

## 1. 交付范围

| 项 | 结果 |
|---|---|
| 心跳不得复活软注销（P1-1 主因） | `runtime_service.record_heartbeat`：Runtime `revoked` → `ApiError(403, "RUNTIME_REVOKED")`，**在任何 `status`/`last_seen_at` 写入之前抛出**；Node 同口径 `NODE_REVOKED`。`revoked` 是终态，心跳不再有写权限 |
| 注销主动断开控制 WS（P1-1 副因） | `ControlHub.disconnect()`（摘连接 → 失败挂起命令 → `close(4001)`）+ 线程安全 `request_disconnect()`；`revoke_runtime` 在**显式 commit 之后**调用 |
| 纵深防御 | `ControlHub.handle_raw()`：任何 `RUNTIME_REVOKED/NODE_REVOKED/DEVICE_REVOKED` NACK 发出后立刻断开该连接（覆盖注销瞬间的并发重连窗口 / 断连投递失败） |
| 三处 revoked 校验一致 | HELLO（既有 403）/ 心跳（本卡 403，零写库）/ 控制通道握手（既有 401 `CREDENTIAL_REVOKED`·`DEVICE_REVOKED`）+ 已建立连接（本卡主动断连） |
| 连带 P2-1（已注销可达） | 后端闸门核实并加回归守卫：`include_revoked=true` / `?status=revoked` 可列出、详情 200、`:deprovision`（revoked 在 `ALLOWED_RUNTIME_STATUSES`）、`:purge`（`_RUNTIME_PURGEABLE_STATUSES`）均可达；`online` 的 deprovision 仍 409 `RUNTIME_NOT_REVOKED`（不放宽）。**前端列表默认隐藏 revoked 且无筛选入口 → 另开前端卡** |
| 契约 | 无路由签名变更；重导后 111 paths、两副本 sha `712c9ef8…f219f` 与重导前逐字节相同 |
| 测试面 | 新增 `tests/test_v12_w4_r2_revoked_heartbeat.py` 5 例（含真实 `TestClient` WSS 全链路） |

未改数据库迁移、未改部署脚本、未改前端。

## 2. 为什么这样修（时序/并发口径）

1. **守卫放在 `record_heartbeat` 而不是 handler**：心跳只有 WS `HEARTBEAT` 一个入口（`/runtimes/self` 只有 provider-secrets，无 HTTP 心跳），放服务层可同时覆盖 Runtime/Node 且未来新增入口不会绕过；`handle_inbound` 已把 `ApiError` 统一映射成带 `error_code` 的 NACK，设备能明确知道身份失效（静默忽略会让设备继续重试）。
2. **注销里先 `db.commit()` 再断连**：`control_connect` 的 `finally` 会用**独立会话**执行 `mark_device_offline`；若注销事务尚未提交，该会话读到的还是旧 `online`，会把状态写回 `offline` 覆盖终态。显式提交后断连 → `mark_device_offline` 看到 `revoked` 幂等跳过（用例断言 DB 仍 `revoked`）。依赖层的收尾 `commit` 是幂等空提交，`DbSession` 的 `scope="function"` 保证提交先于响应。
3. **`request_disconnect` 的线程安全**：`revoke_runtime` 是同步路由（FastAPI 线程池执行），不能直接 `await`；`register()` 捕获控制连接所在 loop，`run_coroutine_threadsafe` 把 `disconnect()` 投递回去，**不等待**结果（断连失败只记日志，不影响注销响应）。`disconnect()` 先摘索引再关 WS —— `is_online()` 立刻为 False，控制面不会再向已注销设备下发命令。
4. **NACK → 断连的兜底**：若「提交后发现连接已重连」或投递失败，注销后的第一条心跳仍会拿到 `RUNTIME_REVOKED` 并立刻断连；被注销设备的控制通道最迟一条心跳即失效（安全语义不再依赖单点）。

## 3. 验证数字

| 证据 | 结果 |
|---|---|
| 基线 `45eb61d` + 本卡新用例 | **3 failed / 2 passed**：`assert 'online' == 'revoked'`（Runtime 心跳复活）、Node 同码、`注销后控制连接仍在 Hub 里` |
| 本卡 HEAD + 本卡新用例 | **5 passed** |
| 定向回归（control/governance/deprovision/registry/list/sec005/openapi/w27/n11/n1） | **177 passed / 1 skipped / 0 failed** |
| 全量 PG 矩阵（PostgreSQL 16.16，独立 schema） | **2319 passed / 8 skipped / 0 failed**（1180.64s） |
| 契约重导 | 111 paths；仓库副本与项目级副本 sha256 同 `712c9ef89a53411bcf7f4ea943d1450b99b25f6bc1f1b94cefdb3a573f8f219f`（未变） |
| 凭据真实值扫描 | `real_value_hits=0`（pattern 命中均为键名） |

## 4. 边界与未覆盖（如实记录）

1. **设备进程侧行为**：控制 WS 被 4001 关闭后，Runtime/Node 的 `control_client` 会重连 → 握手因凭证已撤销返回 `401 CREDENTIAL_REVOKED`，设备日志会持续出现该码（预期：注销即失效；Console 侧不再有连接与写库）。
2. **P2-1 前端部分未在本卡完成**：后端 `include_revoked`/`status` 与 deprovision/purge 已就绪（有回归守卫）；`RuntimeListView` 默认过滤 `revoked` 且筛选无「已注销」选项属前端缺陷，已另开前端卡处理（不在本卡 worktree 改动）。
3. **注销不自动 deprovision**：设计 §6.3 要求「先软注销再人工/自动清理」，本卡只保证注销后清理链路可达（容量释放需 `:deprovision` / `:purge`）。
4. **未在真实浏览器复测**：本卡为后端修复，浏览器级复验交回 tester（真实 WSS 行为已用 Starlette `TestClient` 全链路覆盖）。
