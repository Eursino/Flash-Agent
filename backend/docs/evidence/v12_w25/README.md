# v1.2 W2-5 证据包：Console provision_service + `POST /runtimes/{id}:provision`

**分支** `v1.2/w2-5-console-provision`（基线 `v1.2/w2-4-multiruntime` @ `15f7ada`，未 push，`main` 未动）
**本卡**：两步 provisioning 的 Console 侧（D5）—— `provision_service` + `POST /runtimes/{id}:provision`，
二次确认（D8-1）、`Idempotency-Key` 重放、审计（token 只记 `token_id`）、设计 §5.4 错误码、
控制面下发白名单。
**设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2/§4.3/§4.5/§5.3/§5.4/§6.2/§7；
`docs/requirements_v1.2.md` D5/D8/D14。

---

## 1. 改动清单

| 文件 | 变更 |
|---|---|
| `console/services/provision_service.py`（新，~470 行） | 请求体白名单（未知键 400 `PROVISION_PARAMS_INVALID`）、镜像校验（`validate_image`，禁 latest → 400 `PROVISION_IMAGE_REJECTED`）、Node 前置闸（存在/在线/`container_provision` 能力/容量）、provision 段组装（容器名/卷名从 `shared.protocols.enrollment` 派生，Label 与 `node.ownership.expected_labels` 逐字段一致，env 只放白名单键）、**进程内待下发令牌表**（明文不进 DB/审计）、控制面下发入口 `node_payload`（白名单过滤 + 令牌注入）、拒绝路径审计（写后 `commit` 再抛） |
| `console/api/routes/ops.py` | 新增 `POST /runtimes/{runtime_id}:provision`（201；幂等重放 200）：**重放判定先于二次确认**、Node 前置闸先于确认闸、令牌签发放在 `create_operation(prepare_params=...)`（重放不重复签发）、成功审计 `runtime.provision`（before/after 显式 + detail 只记 token_id） |
| `console/api/schemas.py` | `ProvisionCreate`（`extra="allow"` 以便把未知键映射成 400 而不是 422）；`ConfirmationCreate.action` 增加 `runtime.provision` |
| `console/services/confirmation_service.py` | `GATED_ACTIONS["runtime.provision"]`（`RUNTIMES_WRITE`，与 `runtime.recreate` 同口径 `global_scope=False`） |
| `console/services/operation_service.py` | `OPERATION_TYPES` 增加 `provision`；抽出 `find_replay`（只读幂等查重，与 `create_operation` 共用目标一致性校验） |
| `console/control/plane.py` | `_collect_operations` 对 `provision` 经 `provision_service.node_payload` 组装 `provision` 段（白名单），令牌在下发时注入 env |
| `console/config.py` | `node_default_capacity: int = 3`（`FA_NODE_DEFAULT_CAPACITY`，与 Node 侧 `FA_NODE_MAX_RUNTIMES` 默认值一致；Node 尚未上报容量，W2-7 可改为读能力字段） |
| `shared/protocols/enrollment.py` | 新增 `runtime_volume_names()`（卷名**唯一**派生点），`runtime_deployment_command` 改用它（人工命令输出逐字节不变） |
| `tests/test_v12_w25_console_provision.py`（新） | 37 例（见 §2） |
| `docs/contracts/openapi.json` | 重导出（110 paths / 147 operations；sha256 `78be8d6e6114cfcfc95424091813d0d1d753474bd57159baaa648f04b91d61dd`） |

未改前端业务代码；未改迁移（`0016` 已由 W2-1 提供 `provision/deprovision` CHECK）。

## 2. 用例覆盖（37 passed）

| 组 | 用例 |
|---|---|
| 正常路径 | Operation `provision/queued` 落库、容器名/卷名/镜像/网络/Label/env 形状、`token_id` 入参、health 默认 120s、与人工部署命令同名同卷 |
| 审计 | `runtime.provision` success **按真实快照重算 before/after 哈希**、detail 只有 `token_id`、确认链可追溯 |
| 令牌 | 全局扫描 DB（`fa_operations`/`fa_audit_events`/`fa_enrollment_tokens`）与响应体：明文 token 0 命中；`operations/{id}` 详情 0 命中 |
| 幂等 | 同 Key 重放 200 同一 Operation、**不重复签发令牌/不重复审计**、重放**无需**第二次确认；跨 Runtime 复用 Key → 409；body 形式 Key；缺 Key 400；头/体不一致 400 |
| 二次确认 | 无凭据 403 `CONFIRMATION_REQUIRED` 且零副作用（无 Operation/无令牌）；intent 偷换 403 `CONFIRMATION_INTENT_MISMATCH` |
| 错误码 | 未知键 400、非法镜像（latest/裸引用/空格）400、timeout 越界 400、旧 Node 400 `NODE_PROVISION_UNSUPPORTED`（+ denied 审计）、离线 400、hub 断连 400、无 Node 400、容量 409、注销 409、未知 Runtime 404、在途 Operation 409 |
| 并发闸 | `queued/accepted/running/unknown` 在途 → 409；`reconcile_required`（人工出口）允许重新发起 |
| 越权 | viewer 403 且响应体不含 node_id/镜像；scoped 运维只能 provision 范围内 Runtime（范围外 403、范围内 201）；摘掉 `NODES_WRITE` 后 403（双权限真实生效） |
| 下发 | `_collect_operations` 真实路径：payload 只含白名单键、`provision.env.FA_ENROLLMENT_TOKEN` == 内存待下发令牌、顶层无 `image`；往 `request_json` 注入 `privileged`/`binds` 后下发仍被过滤；清空内存令牌（模拟 Console 重启）后自动重签并回写新的 `token_id`（+ `runtime.provision.token_reissue` 审计，before/after 显式） |
| 双端契约 | Console 组装的 `provision` 段直接喂给 Node 的 `normalize_provision_request`（`ProvisionPolicy(allowed_image_prefixes=("flash-agent-runtime",))`）→ 通过，容器名/镜像/卷/health/init 逐项相等；Console Label == `node.ownership.expected_labels`；未知键被 Node 以 `PROVISION_PARAMS_INVALID` 拒绝 |
| 终态收敛 | Node 最终 `OPERATION_PROGRESS(phase=completed,status=succeeded)` → Operation `succeeded`（否则控制面永远重投） |

## 3. 先红 → 后绿（证伪）

- **先红**：把本卡用例拷进基线树 `15f7ada` 运行 → collection error
  `ImportError: cannot import name 'provision_service' from 'console.services'`
  （`logs/baseline_15f7ada.log`），即旧代码不具备该能力。
- **后绿**：本卡 HEAD 上同文件 **37 passed**（`logs/w25_suite.log`）。

### 3.1 变异矩阵（12/12 全红，`SURVIVORS: []`）

| # | 注入缺陷 | 结果 | 被谁杀 |
|---|---|---|---|
| M1 | 下发时不再按白名单过滤 provision 段 | **KILLED**（1 failed） | `test_plane_payload_drops_unknown_provision_keys` |
| M2 | `runtime.provision` 不登记为受确认动作 | **KILLED**（30 failed） | 全部走确认闸的用例 + `CONFIRMATION_REQUIRED` 用例 |
| M3 | 路由不再先判定幂等重放 | **KILLED**（3 failed） | 幂等重放/跨 Runtime 冲突用例 |
| M4 | 容量预检失效 | **KILLED**（1 failed） | `PROVISION_CAPACITY_EXCEEDED` |
| M5 | 旧 Node 能力缺失不再拦截 | **KILLED**（1 failed） | `NODE_PROVISION_UNSUPPORTED`（含 denied 审计） |
| M6 | 令牌明文写进 `request_json` | **KILLED**（1 failed） | 明文 0 命中用例 |
| M7 | 双权限退化成「只校验 runtime 权限」 | **KILLED**（1 failed） | `test_provision_requires_nodes_write_permission_...` |
| M8 | Label 的 node_id 写错 | **KILLED**（3 failed） | spec 形状 + Node 纯校验 + 同名派生命名用例 |
| M9 | 下发注入的令牌不是本次签发的那枚 | **KILLED**（1 failed） | `test_plane_payload_injects_token_and_only_whitelisted_keys` |
| M10 | 成功审计的 after 快照丢了 `token_id` | **KILLED**（1 failed） | `test_provision_audit_has_before_after_and_token_id_only`（按快照重算哈希） |
| M11 | 并发闸反向 | **KILLED**（15 failed） | 在途 409 + 幂等重放组 |
| M12 | 重放判定移到确认闸之后 | **KILLED**（2 failed） | 幂等重放用例（原凭据已 consume → 403） |

脚本：`scripts/mutate_w25.py`（对 HEAD 逐条注入 → 跑本文件 → 回滚）；
原始：`logs/mutation_matrix.log`、`logs/mutation_summary.json`。

## 4. PG 全量矩阵

- 解释器：主仓 `.venv`；`PYTHONPATH=<本卡 worktree>`（worktree 无 `.venv`）。
- 数据库：测试服务器 `192.168.112.55` 的 `flashagent` 库（`secret/pg.env`），每用例独立 schema。
- 原始：`logs/pg_matrix.log` + `logs/pg_matrix.xml`。

- **结果（最终树）**：**2171 passed / 8 skipped / 0 failed in 1041.40s**（`tests=2179`，
  `logs/pg_matrix.log` + `logs/pg_matrix.xml`）。
- 8 skipped 均为既有条件跳过（如无 `pg_dump/pg_restore` 的备份链路）。
- 上一轮（新增「终态收敛」用例之前的 36 例版本）：2170 passed / 8 skipped / 0 failed（1053.35s，
  `logs/pg_matrix_round1_t36.log`），两轮均 **0 failed**。
- `test_sec005_audit_before_after`（静态逐调用点 before/after）、`test_openapi_contract_sync`
  （仓库副本 + 项目级副本各一次）均在矩阵内通过。

## 5. 契约三副本

| 副本 | sha256 | paths / operations |
|---|---|---|
| `backend/flash-agent-backend/docs/contracts/openapi.json`（仓库副本） | `78be8d6e…61dd` | 110 / 147 |
| `docs/contracts/openapi.json`（项目级，前端依赖） | `78be8d6e…61dd` | 110 / 147 |
| `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`（前端镜像） | `78be8d6e…61dd` | 110 / 147 |

- 由 `scripts/export_openapi.py --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json` 一次写出两份，`cmp` 字节级一致；前端镜像用同一份字节覆盖（前端仓库工作树，属前端卡/前端仓库提交域，本卡未提交）。
- 新增内容：path `POST /api/v1/runtimes/{runtime_id}:provision`、schema `ProvisionCreate`、
  `ConfirmationCreate.action` 枚举 `+ runtime.provision`。
- `tests/test_openapi_contract_sync.py` 对仓库副本与项目级副本各断言一次（PG 矩阵内执行）。

## 6. 凭据 0

- 改动面 8 个代码文件扫描 `password|passwd|secret|token[=:]|api[_-]?key|PRIVATE KEY|Bearer|Authorization`
  （`logs/credentials_scan.log`，89 行命中）：**全部是标识符/字段名**（`raw_token`、`confirm_token`、
  `FA_ENROLLMENT_TOKEN`、既有 schema 字段 `password`/`enrollment_token`），无任何明文凭据值。
- 运行时断言：假令牌只存在于进程内存与下发 payload，DB（`fa_operations.request_json`、
  `fa_audit_events.detail_json`、`fa_enrollment_tokens.token_hash`）与响应体均 0 命中明文
  （`test_provision_token_plaintext_never_persisted_or_returned`、`test_operation_detail_never_contains_plaintext_token`）。

## 7. 已知边界 / 交接

- **静态 Runtime 白名单**：若 Node 配置了 `FA_NODE_ALLOWED_RUNTIMES`，Console 新建的 runtime_id
  不在名单里会被 Node 以 `UNAUTHORIZED` 拒绝（W2-4 的口径是「静态名单 ∪ 注册表」，但新 runtime
  尚未进注册表）。部署建议：留空该变量（由 Label + 注册表兜底），或在注册 Runtime 后同步名单。
- **令牌 TTL 3600s**：provisioning 失败重试用尽后令牌可能过期；Console 重启/过期由下发时**重签**
  兜底（本卡已实现并有用例），但「容器已存在但注册未完成」的组合修复（deprovision+provision）
  属 W2-6/W2-7。
- **容量口径**：Console 预检用 `FA_NODE_DEFAULT_CAPACITY`（Node 未上报容量），Node 侧最终闸门是
  `FA_NODE_MAX_RUNTIMES`（注册表计数）；两处默认值一致（3），但改变其一需同步另一处。
- **未覆盖**：`deprovision`/`:purge`（W2-6）、Node 侧 provisioning 阶段细节（W2-2/W2-3）、
  前端一键流程与进度展示（前端卡）。
