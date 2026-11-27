# 工程日志：v1.2 F1 W2-5 —— Console provision_service + `POST /runtimes/{id}:provision`

- **日期**：2026-11-27
- **分支**：`v1.2/w2-5-console-provision`（基线 `v1.2/w2-4-multiruntime` @ `15f7ada`，未 push，`main` 未动）
- **设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2/§4.3/§4.5/§5.3/§5.4/§6.2/§7；
  `requirements_v1.2.md` D5（两步）/D8-1（provision 需二次确认）
- **证据包**：`docs/evidence/v12_w25/`（README + 先红日志 + 36 例 + 12 变异 + PG 矩阵 + 契约三副本 + 凭据扫描）

## 1. 要解决的问题

W2-1..4 之后 Node 侧已经能「拉/验镜像 → 建卷 → chown → create → start → 健康检查」并把
`runtime_id → 容器` 写进注册表，但 **Console 还不能下发 provision**：`fa_operations` 里没有
这条操作类型（W2-1 只改 CHECK）、没有服务层组装 `provision` 段、没有 API、没有二次确认/审计，
控制面 `_collect_operations` 也不会带 `provision` 段。结果就是「Node 有这个能力，Console 用不上」。

本卡补齐 Console 侧：**两步注册流**（`POST /runtimes` 不变 + `POST /runtimes/{id}:provision`）、
**幂等重试**、**二次确认**、**审计**、**设计 §5.4 错误码**、**控制面白名单下发**。

## 2. 关键决策（含与设计字面的差异）

1. **`Idempotency-Key` 重放判定放在二次确认之前**（设计未写顺序，这是本卡的硬约束推导）。
   重放不是一次新的执行：原确认凭据在首次调用时已被 `consume`，若重放还要过闸门就会得到
   403 `CONFIRMATION_ALREADY_USED` —— 幂等形同虚设。因此先 `operation_service.find_replay`
   （只读查重，同 Key 换 Runtime/类型仍 409），命中即 200 返回既有 Operation，不消费凭据、
   不重复签发令牌、不重复审计。
2. **令牌明文只放进程内存，DB/审计只留 `token_id`**（设计 §4.1 口径 2 / §5.3）。
   - 建 Operation 时签发令牌，明文进 `provision_service._PENDING`（有界 256，进程内）；
   - 控制面 `_collect_operations` 下发时才注入 `provision.env.FA_ENROLLMENT_TOKEN`；
   - 进程重启 / 令牌过期 → 下发时**重新签发**并把新 `token_id` 回写 `request_json`，同时写
     `runtime.provision.token_reissue` 审计（before/after 显式）。这满足设计 §5.3 的
     「重试时重新签发」语义，又不必把明文落库（落库意味着 DB 备份/审计导出都会带走它）。
3. **双权限按资源范围校验，而不是 `require_global`**（设计 §6.2 字面写的是 global）。
   与 SEC-007 R2 的既有结论一致：`runtime.recreate` 也不要求全局范围，否则 group/runtime
   范围的运维会被闸门「夺权」。这里 `RUNTIMES_WRITE` 走 runtime scope 链、
   `NODES_WRITE` 走 node scope 链（`resolve_node_scope_chain`），越界仍 403。
4. **不把 `image` 加进 `ALLOWED_OPERATION_PARAMS`**（设计 §4.3 曾建议）。
   Node 侧 `_precheck`/`_validate` 对**顶层** `image` 是硬拒绝（防参数透传），而 provision 的
   镜像在 `provision.image` 里。给 `POST /operations` 放行顶层 `image` 只会造出「Console 接受、
   Node 拒收」的死路；provision 的镜像走本端点自己的 body 白名单 + `validate_image`。
5. **`reconcile_required` 不阻塞新的 provision**（设计 §6.2 字面是「未终态都阻塞」）。
   当前没有任何取消/重置 Operation 的 API，若把对账态也算在途，卡住的 Runtime 就永远无法重试
   上线。因此在途集合取 `{queued, accepted, running, unknown}`；`reconcile_required` 视为
   **人工出口**，允许带新 Key 重新发起（用例 `test_provision_allowed_after_reconcile_required` 固化）。
6. **容量预检用 Console 侧 `FA_NODE_DEFAULT_CAPACITY`（默认 3）**：Node 还没在 HELLO 里上报
   容量（W2-7 域）。Console 侧只是**预检**（同 Node 未注销 Runtime 行数），最终闸门仍是 Node
   的注册表计数（`FA_NODE_MAX_RUNTIMES`，默认同为 3）。
7. **容器名/卷名单一派生点**：新增 `shared.protocols.enrollment.runtime_volume_names()`，
   人工部署命令与 Node provisioning 共用；避免「自动 provision 一套卷、人工接手看另一套空卷」。
8. **拒绝也留审计**（`runtime.provision` outcome=`denied`）：`record_audit` 后**显式 commit**
   再抛错 —— `get_db` 在异常路径会 rollback，不提交就等于没有审计（AUD-006 M-1 口径）。

## 3. 实现要点（文件级）

| 文件 | 要点 |
|---|---|
| `console/services/provision_service.py`（新） | body 白名单/镜像校验/Node 前置闸/容量预检；`build_provision_spec`（容器名、卷、Label、env、health、init、limits）；`node_payload`（下发白名单 + 令牌注入）；`_PENDING` 进程内令牌表（`remember/pending/forget/reset`，上限 256，过期视为不存在）；`token_for_dispatch`（重签 + 回写 + 审计）；`audit_denied`（写后提交） |
| `console/api/routes/ops.py` | `POST /runtimes/{runtime_id}:provision`：权限 → Runtime/范围 → Key 解析（头/体二选一，冲突 400）→ body 校验 → 幂等重放 → Node 前置闸（拒绝即审计）→ 确认闸 → 组装 spec → `create_operation`（`prepare_params` 里做并发闸 + 签发令牌）→ 内存登记令牌 → 消费凭据 + 成功审计 |
| `console/services/operation_service.py` | `OPERATION_TYPES += provision`；`find_replay` 抽出（`create_operation` 复用，保持「幂等判定唯一实现」） |
| `console/control/plane.py` | provision 段经 `node_payload` 白名单过滤后下发；令牌在下发时注入；组不出来就跳过本 tick（不假装成功） |
| `console/services/confirmation_service.py` | `runtime.provision` 进 `GATED_ACTIONS`（`RUNTIMES_WRITE`, `global_scope=False`） |
| `console/api/schemas.py` | `ProvisionCreate`（`extra="allow"` → 未知键由服务层报 400 而不是 pydantic 422）；`ConfirmationCreate.action` 加 `runtime.provision` |
| `console/config.py` | `node_default_capacity` |
| `shared/protocols/enrollment.py` | `runtime_volume_names()`；人工命令输出逐字节不变（既有用例覆盖） |

## 4. 验证（真实输出）

- **先红**：基线 `15f7ada` + 本卡用例 → `ImportError: cannot import name 'provision_service'`
  （`docs/evidence/v12_w25/logs/baseline_15f7ada.log`）。
- **后绿**：本卡用例 **37 passed**（`logs/w25_suite.log`）。
- **变异矩阵 12/12 全红，`SURVIVORS: []`**（白名单丢弃/确认闸缺失/重放顺序/容量闸/能力闸/
  令牌落库/双权限退化/Label 错/令牌注入错/审计丢 token_id/并发闸反向；在 36 例版本上执行，
  新增的「终态收敛」用例不参与变异），
  原始 `logs/mutation_summary.json` + `logs/mutation_matrix.log`，脚本 `scripts/mutate_w25.py`。
  - 两轮修正：首轮 M7（摘 `require(NODES_WRITE)`）与 M10（审计 after 丢 `token_id`）存活 ——
    前者因为 `require_scoped(NODES_WRITE, ...)` 仍在（说明守卫冗余但不缺失），把变异改成
    「两条都摘」并新增「摘掉 NODES_WRITE 后必须 403」的用例；后者因为断言只看哈希非空，
    改成**按业务快照重算 `content_hash` 逐字段比对**。修正后 12/12 全红。
- **契约三副本**：仓库副本 == 项目级副本 == 前端镜像，`sha256=78be8d6e…61dd`，
  **110 paths / 147 operations**（新增 1 path / 1 operation + `ProvisionCreate` +
  `ConfirmationCreate.action` 枚举项）。
- **凭据 0**：8 个代码文件扫描 89 行命中，全为标识符/字段名；运行期断言 DB/审计/响应体对
  令牌明文 0 命中。

- **PG 全量矩阵（最终树）**：**2171 passed / 8 skipped / 0 failed in 1041.40s**
  （`docs/evidence/v12_w25/logs/pg_matrix.log`）；上一轮 36 例版本 2170 passed / 0 failed
  （`logs/pg_matrix_round1_t36.log`）。`test_sec005_audit_before_after` 与
  `test_openapi_contract_sync`（两份后端副本）在矩阵内通过。

## 5. 风险与边界

- **静态 Runtime 白名单**（`FA_NODE_ALLOWED_RUNTIMES`）：Console 新建的 runtime_id 不在静态
  名单、也还没进 Node 注册表 → Node 以 `UNAUTHORIZED` 拒绝。部署建议留空该变量（Label + 注册表
  兜底）；这是 W2-4 已记录的兼容口径，本卡未改 Node 行为。
- **令牌 TTL 3600s**：provisioning 重试耗尽后令牌可能过期；重签只解决「下发时没有可用令牌」，
  「容器在跑但 Runtime 从未注册成功」的组合修复（deprovision + provision）属 W2-6/W2-7。
- **内存令牌表是进程内状态**：多 Console 实例部署下，下发请求必须落在签发它的实例上；当前
  控制面单实例（v1.1 不变量），若未来多实例需换成共享存储（会把明文重新落库，需单独裁决）。
- **容量预检**：Console 与 Node 两处默认值（`FA_NODE_DEFAULT_CAPACITY` / `FA_NODE_MAX_RUNTIMES`）
  需人工保持一致；不一致时以 Node 为准（Console 只是提前失败）。
- **未覆盖**：`deprovision` / `:purge`（W2-6）、Node 侧阶段编排（W2-2/3）、前端一键流程/进度（前端卡）。

## 6. 交接

- **W2-6（deprovision / `:purge`）**：`OPERATION_TYPES` 里 `deprovision` 仍**未**放行（本卡只开
  provision）；`confirmation_service.GATED_ACTIONS` 已能承载 `runtime.deprovision` 的同类闸门；
  `:purge` 的「受管容器 409 `RUNTIME_CONTAINER_PRESENT`」需要读 Node 注册表状态（W2-7 出参后可用）。
- **W2-7（协议 payload / 能力上报）**：若 Node 开始上报 `max_runtimes`，把
  `provision_service.node_capacity()` 改成优先读能力字段；`runtime_id/容器名` 已在 `request_json.provision`。
- **前端**：`POST /api/v1/runtimes/{id}:provision` 的请求体 = `{image?, timeout_seconds?}`；
  确认动作 `runtime.provision`、intent = `{"params": {image?, timeout_seconds?}}`（只含显式字段，
  服务端默认值不进摘要），凭据头 `X-Confirmation-Id` + `X-Confirm-Token`；幂等键放
  `Idempotency-Key` 头（或 body `idempotency_key`，两者不可并存不同值）。
