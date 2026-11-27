# v1.2 W2-6 证据包：Runtime deprovision + `:purge` 集成 + 人工回退命令

**分支** `v1.2/w2-6-deprovision`（基线 `v1.2/w2-5-console-provision` @ `6edc214`，未 push，`main` 未动）
**本卡**：把 F1 provisioning 的**销毁面**接通 —— Console `POST /runtimes/{id}:deprovision`
（D8：卷默认保留、删卷需二次确认）、`:purge` 的孤儿容器闸（D8-2）、审计
`runtime.deprovision` / `runtime.purge_force`，以及**人工命令回退**（部署命令仍可签发 +
deployn 拒绝时带人工清理命令）。
**设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2（deprovision payload）/
§5.2（状态）/§5.4（错误码）/§6.3（deprovision + purge 的孤儿容器约束）；需求 D8。

---

## 1. 改动清单

| 文件 | 变更 |
|---|---|
| `console/services/deprovision_service.py`（新，406 行） | 请求体白名单（未知键 400 `DEPROVISION_PARAMS_INVALID`）、**卷默认保留**（`remove_volumes` 缺省 False；给卷名不说删卷 → 400）、卷归属校验（只允许本 Runtime 派生卷名 → 400 `DEPROVISION_VOLUME_NOT_OWNED`）、Runtime 状态闸（`online`/`degraded` → 409 `RUNTIME_NOT_REVOKED`）、Node 前置闸（存在/在线/`container_provision`，**拒绝详情带 `manual_command`**）、容器存在性推断 `container_state`（操作账本）、下发段白名单 `node_payload`、并发闸、拒绝路径审计（写后 commit） |
| `console/api/routes/ops.py` | 新增 `POST /runtimes/{runtime_id}:deprovision`（201；幂等重放 200）：**重放判定先于二次确认**、Runtime/Node 前置闸先于确认闸、删卷走 `runtime.deprovision` 二次确认（摘要绑定 `{remove_volumes, volume_names}`）、成功审计 `runtime.deprovision`（before/after 显式） |
| `console/api/routes/fleet.py` | `:purge` 增加**孤儿容器闸**（409 `RUNTIME_CONTAINER_PRESENT` + `manual_command`）、`force=true`（system_admin + `runtime.purge_force` 二次确认 + 独立审计）、响应新增 `container_presence` / `forced` |
| `console/services/confirmation_service.py` | `GATED_ACTIONS` 增加 `runtime.deprovision`、`runtime.purge_force`（均 `global_scope=False`，与 recreate 同口径） |
| `console/api/schemas.py` | `DeprovisionCreate`（`extra="allow"` + `Any` 字段：非法值统一由服务层映射成 400，不被 pydantic 422 抢先）；`ConfirmationCreate.action` 枚举 `+runtime.deprovision/+runtime.purge_force`；`RuntimePurgeOut` `+container_presence/+forced` |
| `console/control/plane.py` | `_collect_operations` 对 `deprovision` 经 `deprovision_service.node_payload` 组装并白名单过滤后下发（无令牌注入） |
| `console/services/operation_service.py` | `OPERATION_TYPES` 增加 `deprovision`（DB CHECK 由 W2-1 迁移 0016 已放行，本卡无迁移） |
| `shared/protocols/enrollment.py` | 新增 `runtime_teardown_command()`：**人工清理命令**（容器名/卷名与自动路径同一派生规则；默认只删容器） |
| `tests/test_v12_w26_deprovision_purge.py`（新） | 57 例（见 §2） |
| `docs/contracts/openapi.json` | 重导出（**111 paths / 148 operations**；sha256 `cd38cdb2…663e`） |

未改前端业务代码；**未改数据库迁移**（`0016` 已含 `deprovision` CHECK）。

## 2. 用例覆盖（57 passed）

| 组 | 用例 |
|---|---|
| 正常路径 | Operation `deprovision/queued` 落库；**默认段 == `{"remove_volumes": false}`**（卷名字段压根不出现）；有 provisioning 证据才下发固定 `container_name`；审计 before/after **按真实快照重算哈希** |
| 幂等 | 同 Key 重放 200 同一 Operation + 不重复审计；**删卷重放不再要第二次确认**（M12 逃逸闭环）；跨 Runtime 复用 Key 409；缺 Key 400；头/体不一致 400 |
| D8 卷默认保留 | `remove_volumes=true` 无卷名 400；**`remove_volumes=false` 给卷名 400**（歧义拒绝，不做隐含推导）；卷名必须属于本 Runtime（否则 400 `DEPROVISION_VOLUME_NOT_OWNED`）；非法 body（未知键/非布尔/非数组/非字符串元素）一律 400；重复卷名去重 |
| D8 删卷二次确认 | 无凭据 403 `CONFIRMATION_REQUIRED` 且**零副作用**（无 Operation/无 success 审计）；有凭据 201 + 凭据一次性；**确认 intent 偷换**（确认 1 卷、执行 2 卷）403 `CONFIRMATION_INTENT_MISMATCH`；默认路径零确认 |
| 生命周期/入口 | 未知 Runtime 404；`online`/`degraded` 409 `RUNTIME_NOT_REVOKED`；`pending`/`revoked`/`offline` 允许；viewer 403；摘掉 `NODES_WRITE` 403（双权限）；在途 provision/deprovision 409；`reconcile_required` 允许重新发起（人工出口） |
| 人工回退 | 无 Node / 离线 / hub 断连 / 旧 Node 四种拒绝都带 `manual_command`（含容器名，且**不含卷删除**）；`manual_command` 与 `runtime_teardown_command` 逐字一致 |
| 控制面下发 | 真实 `_collect_operations`：段只含白名单键、无令牌；注入 `binds`/`privileged` 后被过滤；段缺失时本 tick 不下发 |
| 双端契约 | Console 段直接喂 Node `Supervisor.execute("deprovision")`（NoopBackend）：阶段 `deprovisioning→deprovisioned`、容器真的被删、删卷时恰好 2 次 `remove_volume`、默认路径 0 次；Node 侧拒绝「remove_volumes 无卷名」与未知键 |
| `:purge`（D8-2） | 从未 provisioning → 200（`never_provisioned`，兼容 v1.1）；**有容器证据 → 409 `RUNTIME_CONTAINER_PRESENT`**（含容器名 + manual_command，Runtime 未被删）；deprovision 成功后可删（`deprovisioned`）；provision 失败可删（`provision_failed`）；`reconcile_required` 仍 `RUNTIME_BUSY`（既有口径）；`force` 非超管 403 `PURGE_FORCE_FORBIDDEN`；`force` 无确认 403；`force` + 超管 + 确认 → 200 + `runtime.purge` 与 `runtime.purge_force` 两条审计；force 确认 intent 偷换 403 |
| 人工部署命令仍可用 | `POST /runtimes/{id}/enrollment` 在「无 Node / 新 Node / 旧 Node」三态都返回完整 `deployment.command`（容器名/双卷/`docker run -d`/`token_env`），provisioning 未改变注册流 |

## 3. 先红 → 后绿

- **先红**：把本卡用例拷进基线树 `6edc214` 运行 → collection error
  `ImportError: cannot import name 'deprovision_service' from 'console.services'`
  （`logs/baseline_6edc214.log`）。
- **后绿**：本卡 HEAD 上同文件 **57 passed**（`logs/w26_suite.log`）。
- 定向回归（验证副本，两份契约副本均为新导出）：**309 passed / 2 skipped / 0 failed**
  （`logs/regress_batch.log`，含 `test_openapi_contract_sync` 两副本、`test_sec005_audit_before_after`、
  provision/purge/node/operation 全套）。

### 3.1 变异矩阵（14/14 全红，`SURVIVORS: []`）

脚本 `scripts/mutate_w26.py`（逐条文本注入 → 跑本文件 → 覆盖还原，三副本并行）；原始 `logs/mutation_run*.log`。

| # | 注入缺陷 | 结果 |
|---|---|---|
| M1 | 卷默认保留反转（缺省 `remove_volumes=True`） | KILLED（24 failed） |
| M2 | `remove_volumes=false` 给卷名不再拒绝 | KILLED（1） |
| M3 | 卷归属校验失效（允许删别的 Runtime 的卷） | KILLED（1） |
| M4 | 删卷不再要求二次确认 | KILLED（3） |
| M5 | 在线机器可直接 deprovision | KILLED（2） |
| M6 | 拒绝时不给人工作业命令 | KILLED（4，首轮投毒写法无效→修正后红） |
| M7 | `:purge` 不再拦「容器可能还在」 | KILLED（1） |
| M8 | force purge 不再要求超管 | KILLED（1） |
| M9 | force purge 不再二次确认 / 不写 `runtime.purge_force` | KILLED（3） |
| M10 | 下发的 deprovision 段不再过滤未知键 | KILLED（1） |
| M11 | deprovision 成功后仍判容器存在（purge 永久 409） | KILLED（1） |
| M12 | 幂等重放判定被移除 | KILLED（**首轮逃逸** → 补「删卷重放无需二次确认」用例后 1 failed） |
| M13 | 双权限退化成只校验 runtime 权限 | KILLED（1） |
| M14 | 删卷时不再下发卷名 | KILLED（4） |

**M12 逃逸的教训（已闭环）**：原用例只覆盖「默认路径重放」，而重放早退只在
**需要确认**的分支上可观测（默认路径两条路都返回 200）。补例
`test_idempotent_replay_of_volume_deletion_needs_no_second_confirmation` 后转红。

## 4. PG 全量矩阵

- 解释器：主仓 `.venv`；`PYTHONPATH=<验证副本>`（worktree 无 `.venv`）。
- **为什么在 scratch 副本里跑**：`test_openapi_contract_sync` 的第二个参数是
  `ROOT.parents[1]/docs/contracts/openapi.json`；在 `.worktrees/<id>` 里该路径会解析到
  主仓 `backend/flash-agent-backend/docs/contracts/openapi.json`（属于 main 的陈旧副本），
  于是「项目级副本」这一项在 worktree 里根本测不到真正的前端依赖副本。因此把最终树
  `tar` 成 `<scratch>/w26_verify1/backend/flash-agent-backend`，并把新契约放到
  `<scratch>/w26_verify1/docs/contracts/openapi.json` —— **两份副本都是本卡导出物**，
  与真实仓库布局同构（`logs/pg_matrix.log` / `pg_matrix.xml`）。
- 数据库：测试服务器 `192.168.112.55` 的 `flashagent` 库（`secret/pg.env`），每用例独立 schema。
- **结果（最终树）**：**2228 passed / 8 skipped / 0 failed in 1140.05s**（`tests=2236`，
  `logs/pg_matrix.log` + `logs/pg_matrix.xml`；JUnit：`failures=0 errors=0 skipped=8`）。
  8 skipped 均为既有环境条件跳过（无 `pg_dump/pg_restore`、64 位平台符号位用例）。

## 5. 契约三副本

| 副本 | sha256 | paths / operations |
|---|---|---|
| `backend/flash-agent-backend/docs/contracts/openapi.json`（仓库副本） | `cd38cdb2…663e` | 111 / 148 |
| `docs/contracts/openapi.json`（项目级，前端依赖） | `cd38cdb2…663e` | 111 / 148 |
| `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`（前端镜像） | `cd38cdb2…663e` | 111 / 148 |

- 由 `scripts/export_openapi.py --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json` 一次写出两份，`cmp` 字节级一致（`logs/contract_hashes.log`）。
- 前端镜像同步为同一字节，**未提交**（属前端仓库/前端卡域，与 W2-5 同口径）。
- 新增内容：path `POST /api/v1/runtimes/{runtime_id}:deprovision`、schema `DeprovisionCreate`、
  `RuntimePurgeOut` 增 `container_presence`/`forced`、`ConfirmationCreate.action` 枚举 `+2`。

## 6. 数字汇总

| 项 | 数字 |
|---|---|
| 本卡用例 | **57 passed** |
| 基线红 | collection `ImportError`（`6edc214`） |
| 变异 | **14/14 KILLED**（含 M12 逃逸→补例闭环） |
| 定向回归 | **309 passed / 2 skipped / 0 failed** |
| PG 全量矩阵 | **2228 passed / 8 skipped / 0 failed**（2236 tests，1140.05s，JUnit `failures=0 errors=0`） |
| 契约 | 111 paths / 148 operations，三副本同 sha256 `cd38cdb2…663e` |
| 凭据 | 改动面 0 命中；全树真实值扫描见 §7 |

## 7. 凭据扫描（0 命中 + 一条历史发现）

- 脚本 `scripts/scan_credentials.py`：模式面（`password|secret|token[=:]|api_key|Bearer|Authorization`）
  + **真实值面**（`secret/*.env` 中 `PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE` 取值全文匹配，
  含 ``user:password@host`` 形式的连接串）——只查键名不算扫描（SEC-PRE-1 教训）。
- 结果（`logs/credentials_scan.log`，**扫描脚本自带打码**：命中行落盘前把真实值替换为
  `***REDACTED***`，避免「证据日志本身成为泄漏面」）：全树 **1471 文件 / 26.6 MB**，
  `real_value_hits=24`，全部落在 `docs/evidence/v12_w1_4/`（见下发现项），
  **本卡改动面（console/*、shared/*、tests/*、docs/contracts/*、docs/evidence/v12_w26/*）0 命中**；
  模式面 5513 行命中全部是标识符/字段名
  （`raw_token`、`confirm_token`、`FA_ENROLLMENT_TOKEN`、既有 schema 字段）。
- 作用域复核（`logs/credentials_scan_w26_scope.log`）：只扫本卡证据目录
  → 19 文件 / 362 KB，**pattern_hits=233，real_value_hits=0**（exit 0）。
- `grep -cF "$PG_OWNER_PASSWORD" docs/evidence/v12_w26/logs/credentials_scan.log` → **0**；
  整个 `docs/evidence/v12_w26/` 目录命中真实密码值的文件数 → **0**。
- **发现（非本卡引入，lead 已在 main `6a7f3c8` 处置）**：
  `docs/evidence/v12_w1_4/pg_matrix_round1_head_mismatch.log` 与
  `postgres_matrix_round1.xml`（v1.2 W1-4 证据，commit `85bf363`）各含
  **PG_OWNER_PASSWORD 真实值 6 行**（每行被两个探测器各命中 1 次 → 24 条 hit），
  与 SEC-PRE-1 同一泄漏形态。本卡分支基线早于 main `6a7f3c8` 脱敏提交，故本分支仍见旧值；
  本卡未改这些文件（属其它卡证据），**合入时保留 main 的脱敏版**。

## 8. 口径与偏离（审查重点）

1. **purge 的容器存在性判定**：设计 §6.3 说「Node 在线且存在受管容器 → 409」，但 Console
   没有同步询问 Node 的 RPC（只有异步指令通道）。本卡用**操作账本**推断
   （最近的 provision 是 succeeded/unknown/reconcile_required 且其后无成功 deprovision →
   `provisioned`）。这比「问 Node」更严格：Node 离线/被删时反而更需要拦。`never_provisioned`
   （人工部署/未 provisioning）保持 v1.1 行为（不拦），风险与修复前一致。
2. **force purge 除超管外还要二次确认**（`runtime.purge_force`）：设计只写「超管 + 审计」，
   本卡把 D8「purge 二次确认」落到 force 路径（摘要绑定 `container_presence`/`container_name`，
   环境在确认后变化会被 `CONFIRMATION_INTENT_MISMATCH` 拒绝）。
3. **新错误码**（设计 §5.4 未列全，需前端按码分支）：`DEPROVISION_PARAMS_INVALID`、
   `DEPROVISION_VOLUME_NOT_OWNED`、`RUNTIME_NOT_REVOKED`、`PURGE_FORCE_FORBIDDEN`；
   `RUNTIME_CONTAINER_PRESENT` 沿用设计里的名字。
4. **deprovision 的 `container_name` 只在有 provisioning 证据时下发**：人工部署的容器名由 Node
   自己的寻址（注册表 → `FA_NODE_RUNTIME_CONTAINER` 回落）决定，写死 Console 猜的名字会让
   Node 以「容器名与 runtime_id 寻址不一致」拒绝（Node 侧 W2-4 的防越权校验）。
5. **deprovision 不改 `Runtime.status`**：设计 §5.2「deprovision 后保持 revoked」；本卡对
   `pending/revoked/offline` 一律只删容器，状态由注销/Purge 决定。

## 9. 已知边界 / 交接

- **W2-7（payload 扩展）**：`control_client` 与 `plane` 是热点；本卡只在
  `plane._collect_operations` 加了 6 行 `elif deprovision`，热点冲突面很小但要串行。
- **前端**：`:deprovision` 的确认弹窗（删卷需 `POST /confirmations` action=`runtime.deprovision`，
  intent 必须与请求体同形）与 purge 的 409 引导文案属前端卡；契约已就位。
- **`:purge` force 路径**：删除 DB 行不会删容器，`runtime.purge_force` 审计里留了
  `manual_command` 供事后清理；建议部署文档给出「先 deprovision 再 purge」的操作顺序。
- **密码泄漏**见 §7 的发现项。
