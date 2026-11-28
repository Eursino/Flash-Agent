# v1.2 W4-FIX-BE 证据包：A 类后端修复（P2-1 人工出口 / P2-2 容量死锁 / P3-3 错误码）

**分支** `v1.2/w4-fix-be`（基线 `dc9f660`，独立 worktree `.worktrees/t_37ec05f1`；未 push，`main` 未动）
**输入**：`docs/test_report_v12_integration.md` §P2-1/§P2-2/§P3-3（t_fe12badb W4 集成测试真实缺陷）
**设计口径**：`docs/design/v1.2/01_node_provisioning.md` §4.7/§4.7.1（失败即人工出口）/§5.1（失败终态）/§5.4（错误码）/§7（旧 Node 兼容）

---

## 1. 改动清单

| 文件 | 变更 |
|---|---|
| `shared/protocols/provisioning.py` | 新增 `node_error_code()`（从壳码 `COMMAND_REJECTED` 的回执里回收节点原始码，P3-3）；`manual_fallback()` 扩展为**所有**失败终态可用（`error_code`/`detail`/`remove_volumes`，deprovision 命令与 `runtime_teardown_command()` 同源，provision 保持 `command=""` 由 enrollment 端点现签）；新增 `failure_message()`（原始码 + 节点原文 + 人工出口，≤1000 字符） |
| `console/services/provisioning_fallback.py`（新） | Console 侧**唯一**失败出口组装点：`fallback_for()` / `node_failure()` / `operation_section()`；被 plane 与 handlers 共用，避免三处各写一套 |
| `console/control/plane.py` | `_map_node_rejection()`：旧 Node 降级分支**逐字保持**；其它 provision/deprovision 失败改为「保留节点原始码 + 写 `manual_fallback`」；`_collect_operations()` 的 `params_rejected` 分支同样落人工出口 |
| `console/control/handlers.py` | `OPERATION_PROGRESS(status=failed)`：旧 Node 映射不变，其它失败保留原始码（顶层/`details.error_code` 两处都认）并合并写 `manual_fallback`（Node 自带 details 不覆盖） |
| `console/services/provision_service.py` | 容量预检 409 `PROVISION_CAPACITY_EXCEEDED` 的 `details` 增加 `manual_fallback`（无 Operation 可看的失败面也有出口） |
| `node/provisioner.py` | 容量统计只计**活跃**受管容器（`container_counts_toward_capacity()`；`exited`/`dead`/`created` 的 `-bakNN` 备份/残留不计入，状态不可判定仍计入=fail-closed）；`_count_managed()` 返回 `(active, inactive_excluded)`，超限 details 带 `inactive_excluded` |
| `node/ownership.py` | 新增 `inspect_container_labels()`（只读探测归属，404→None，其它后端故障 fail-closed） |
| `node/supervisor.py` | 新增 `deprovision_container_absent()`：无容器可寻址时按幂等成功收敛（**不调用任何删除**），details 带 `container_absent`/`foreign_container`/`foreign_runtime_id`/`manual_command` |
| `node/control_client.py` | `deprovision` 的两条死锁路径收敛：① 注册表未命中且无单容器回落（`RUNTIME_NOT_MANAGED`）→ 幂等成功；② 单容器回落命中**别的 Runtime 的容器** → 跳过删除并成功；其它动作的归属校验仍 fail-closed |
| `tests/test_v12_w4_fix_be.py`（新） | 12 例证伪用例（见 §2） |
| `tests/test_v12_w27_protocol_payload.py` | `test_actionable_nack_is_not_downgraded` → `..._keeps_node_code_and_manual_fallback`：旧断言（`error_code=COMMAND_REJECTED`、`result_json is None`）正是 P3-3/P2-1 缺陷，改为新契约 |
| `tests/test_openapi_contract_sync.py` | 契约「项目级副本」定位修正：worktree（`<repo>/.worktrees/<task>`）下 `ROOT.parents[1]` 会指向**主仓库自己的** `docs/contracts/`（另一个 checkout 的 HEAD）→ 假红；改为按 `.git` 的 `gitdir` 还原主工作树根再取项目根 |

未改前端、未改数据库迁移、未改部署脚本；OpenAPI 面**零变更**。

## 2. 用例覆盖（12 passed）

| 组 | 用例 |
|---|---|
| P2-1 + P3-3（ACK） | 镜像白名单拒绝（`COMMAND_REJECTED` + `PROVISION_IMAGE_REJECTED: …`）→ `error_code=PROVISION_IMAGE_REJECTED`、`error_message` 保留原文、`result_json.manual_fallback={code,operation_type,endpoint,message,command}`、`command==""`、message 含端点与 `docker run` |
| P2-1 + P3-3（ACK 无具体码） | 节点消息不含已知码 → **不造码**，保留 `COMMAND_REJECTED`，但仍给人工出口 |
| P2-1（deprovision 被拒） | 归属校验失败 → `manual_fallback.command` 首行 `docker rm -f fa-runtime-<id8>`，显式删卷确认的卷名带进 `docker volume rm`，message 含节点原文 |
| P2-1 + P3-3（进度路径） | `OPERATION_PROGRESS(failed, details.error_code=PROVISION_HEALTH_TIMEOUT)` → 原始码落库、Node 的 `container` 对账信息保留、`manual_fallback` 合并写入 |
| P2-1（控制面脏段） | 篡改 `provision.env.FA_UNKNOWN` → 不下发、`failed/PROVISION_PARAMS_INVALID`、`manual_fallback` 非空 |
| P2-1（容量 409） | Console 容量预检 409 的 `details.manual_fallback` 指向 enrollment 端点 |
| P2-2a | 3 个 `-bak16` Exited 备份 + 上限 1 → **供给成功**（基线误判容量已满）；1 活跃 + 2 备份 → 仍拒绝（`managed_runtimes=1`、`inactive_excluded=2`，fail-closed 不放松） |
| P2-2b | 回落容器属于别的 Runtime → deprovision 成功收敛（`container_absent=true`、`foreign_runtime_id` 指出归属、`manual_command` 可人工清理），**容器零删除**；无注册表/无回落 → deprovision 成功、`stop` 仍 `RUNTIME_NOT_MANAGED` 拒绝；`restart` 命中别人的容器仍归属校验拒绝；有主容器时 deprovision 照旧删除并清注册表 |

## 3. 先红 → 后绿

- **先红**：本卡用例拷进基线 `dc9f660` 的 worktree（`scratch/w4fix/wt-base`）→ **10 failed / 2 passed**
  （`logs/baseline_dc9f660_new_tests.log`）。2 条通过的正是「不应放宽」的反向守卫
  （别人的容器上 restart 仍拒绝 / 有主容器 deprovision 仍删除）。
- **后绿**：本卡 HEAD 上 **12 passed**（`logs/fix_new_tests.log`）。
- 定向回归（W2-4/2-5/2-6/2-7 + Node provisioner/supervisor + 本卡）：
  **255 passed**（`logs/regress_related.log`）。

## 4. 全量 PG 矩阵

- 命令：`FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=…(secret/pg.env 注入) pytest -o addopts="" tests`
- 结果：**2314 passed, 8 skipped, 0 failed**（`logs/full_pg_matrix.log`；junit `logs/junit_full.xml`）。
- 首轮曾出现 1 failed：`test_openapi_contract_sync::test_contract_matches_live_app_spec[<main repo>/docs/contracts/openapi.json]`
  —— 经核实是 **worktree 路径假设**（见 §1 最后一行），基线 worktree 放在非仓库路径时「跳过该项目级副本」所以看不到；已修测试定位并复跑全绿。

## 5. 契约重导（全副本）

- `scripts/export_openapi.py --output <项目级>/docs/contracts/openapi.json --repo-output docs/contracts/openapi.json`
- 输出 **111 paths**，项目级副本与仓库副本 sha256 **同为 `712c9ef8…f219f`**，且与重导前逐字节相同（本卡不新增/改路由，属预期）。

## 6. 凭据真实值扫描 0

- `scripts/scan_credentials.py .`：`scanned files=1563 bytes=28,413,487 pattern_hits=6490 real_value_hits=0`
  （`logs/credential_scan.log`；pattern 命中是 `token`/`secret` 等**键名**，真实值命中必须为 0）。

## 7. 环境与清理

- 全部测试在独立 worktree `.worktrees/t_37ec05f1` 跑，`main`（`32d42f4`）未动、未 push。
- 基线 worktree `scratch/w4fix/wt-base`（detached `dc9f660`）用于先红证据；宿主机未起任何临时容器。
