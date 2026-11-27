# 工程日志：v1.2 F1 W2-6 —— Runtime deprovision + `:purge` 集成 + 人工回退命令保留

- **日期**：2026-11-27
- **分支**：`v1.2/w2-6-deprovision`（基线 `v1.2/w2-5-console-provision` @ `6edc214`，未 push，`main` 未动）
- **提交**：`0cd4bee`（feat：deprovision 服务/路由 + `:purge` 孤儿容器闸 + 人工回退命令）、
  `4a9dfe5`（test：补幂等重放删卷用例，闭环 M12 变异逃逸）
- **设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2/§5.2/§5.4/§6.3；
  `requirements_v1.2.md` D8（purge 二次确认 + 卷默认保留）
- **证据包**：`docs/evidence/v12_w26/`（README + 先红日志 + 57 例 + 14 变异 + PG 矩阵 + 契约三副本 + 凭据扫描）

## 1. 要解决的问题

W2-1..5 之后 Console 能下发 provision，Node 能建/起容器，但**销毁面没有接通**：
`fa_operations` 里 `deprovision` 类型没被服务层使用、`:purge` 会直接删 Runtime 行却不管
受管容器是否还在（留下孤儿容器永久占着端口/卷/容量）、删卷与否没有任何闸门，
而 provisioning 一旦引入又可能让**人工部署命令**这条老路径失效。

本卡补齐：`POST /runtimes/{id}:deprovision`（D8：**卷默认保留**，删卷需显式 `volume_names`
+ 二次确认）、`:purge` 的**孤儿容器闸**与 `force` 强制路径、审计 `runtime.deprovision` /
`runtime.purge_force`，以及**人工回退**（人工部署命令仍可签发；自动路径拒绝时带人工清理命令）。

## 2. 关键决策

1. **卷默认保留是硬默认，不做隐含推导**：`remove_volumes` 缺省 `False`；
   给卷名却不删卷 → 400（歧义拒绝），要删卷必须显式 `remove_volumes=true` + `volume_names`。
   下发给 Node 的默认段就是 `{"remove_volumes": false}` —— 卷名字段压根不出现。
2. **卷归属校验**：只允许本 Runtime 派生出的卷名（`runtime_volume_names()` 同源），
   否则 400 `DEPROVISION_VOLUME_NOT_OWNED`，防「删别人的卷」。
3. **二次确认只闸删卷**：默认路径（保留卷）零确认；删卷走 `runtime.deprovision`
   二次确认，摘要绑定 `{remove_volumes, volume_names}`，确认 intent 偷换 → 403
   `CONFIRMATION_INTENT_MISMATCH`；凭据一次性。
4. **幂等重放判定先于二次确认**：重放不是新执行，原凭据已被 consume；若重放还过闸门
   就会 403 `CONFIRMATION_ALREADY_USED`，幂等形同虚设。同 Key 换 Runtime/类型仍 409。
5. **`:purge` 的容器存在性用操作账本推断**（Console 没有同步问 Node 的 RPC）：
   最近一次 provision 为 succeeded/unknown/reconcile_required 且其后无成功 deprovision
   → `provisioned`，`force=false` 时 409 `RUNTIME_CONTAINER_PRESENT`（响应带容器名 +
   `manual_command`）；`never_provisioned`（人工部署/未 provisioning）保持 v1.1 行为不拦。
6. **force 除超管外还要二次确认**（`runtime.purge_force`，设计只写「超管+审计」）；
   两条审计并存：`runtime.purge` + `runtime.purge_force`。
7. **拒绝路径也审计**：写后显式 commit 再抛错（`deps.get_db` 异常会 rollback，
   AUD-006 M-1 口径）；审计 before/after 按真实快照重算哈希。
8. **人工回退是产品承诺**：新增 `shared.protocols.enrollment.runtime_teardown_command()`
   生成人工清理命令（容器名/卷名与自动路径同一派生规则，**默认只删容器**），
   Node 前置闸拒绝（无 Node / 离线 / hub 断连 / 旧 Node）时详情带 `manual_command`；
   `POST /runtimes/{id}/enrollment` 在「无 Node / 新 Node / 旧 Node」三态都照常返回完整
   `deployment.command`，provisioning 未改变注册流。

## 3. 改动清单（提交 `0cd4bee` + `4a9dfe5`）

| 文件 | 变更 |
|---|---|
| `console/services/deprovision_service.py`（新，406 行） | body 白名单、卷默认保留/归属校验、Runtime 状态闸、Node 前置闸、`container_state` 推断、`node_payload` 白名单、并发闸、拒绝审计 |
| `console/api/routes/ops.py`（+171） | `POST /runtimes/{runtime_id}:deprovision`（201；重放 200），确认/幂等/审计 |
| `console/api/routes/fleet.py`（+111） | `:purge` 孤儿容器闸 + `force` 路径 + 响应 `container_presence`/`forced` |
| `console/api/schemas.py`（+32） | `DeprovisionCreate`、`ConfirmationCreate.action` 枚举 `+2`、`RuntimePurgeOut` 扩展 |
| `console/control/plane.py`（+8） | `_collect_operations` 组装并白名单过滤 `deprovision` 段（无令牌注入） |
| `console/services/confirmation_service.py`（+11） | `GATED_ACTIONS += runtime.deprovision / runtime.purge_force` |
| `console/services/operation_service.py`（+4） | `OPERATION_TYPES += deprovision`（DB CHECK 由迁移 `0016` 已放行，本卡无迁移） |
| `shared/protocols/enrollment.py`（+29） | `runtime_teardown_command()` 人工清理命令 |
| `tests/test_v12_w26_deprovision_purge.py`（新，1093 行） | 57 例（含 M12 补例） |
| `docs/contracts/openapi.json` | 重导出：111 paths / 148 operations |

未改前端业务代码；未改数据库迁移；未 push；`main` 未动。

## 4. 验证（数字）

| 项 | 结果 |
|---|---|
| 本卡用例 | **57 passed**（`logs/w26_suite.log`） |
| 基线红 | `6edc214` 上 collection `ImportError: cannot import name 'deprovision_service'`（`logs/baseline_6edc214.log`） |
| 变异 | **14/14 KILLED，SURVIVORS: []**（M6 首轮投毒写法无效→修正后红；M12 首轮**逃逸**→补「删卷重放无需二次确认」用例后闭环，`logs/mutation_matrix.log`） |
| 定向回归 | **309 passed / 2 skipped / 0 failed**（含 `test_sec005_audit_before_after`、`test_openapi_contract_sync` 两副本，`logs/regress_batch.log`） |
| PG 全量矩阵 | **2228 passed / 8 skipped / 0 failed**（2236 tests，1140.05s，JUnit `failures=0 errors=0 skipped=8`，`logs/pg_matrix.log` + `logs/pg_matrix.xml`） |
| 契约 | 111 paths / 148 operations，**三副本同 sha256 `cd38cdb2…663e`**（仓库副本 / 项目级 `/docs/contracts` / 前端 snapshot） |
| 凭据 | 本卡证据目录 **0 命中**（作用域扫描 `real_value_hits=0`），`grep -cF "$PG_OWNER_PASSWORD"` 全树日志 **=0** |

证伪覆盖（与设计要求一一对应）：purge 二次确认（无确认 403 零副作用 / 有确认 201 /
intent 偷换 403 / force 需超管+确认）、**卷默认保留**（默认段无卷名、给卷名不删卷 400）、
**显式删卷**（必须 `remove_volumes=true` + 归属本 Runtime 的卷名，Node 侧恰好 2 次
`remove_volume`）、**人工回退命令可用**（四种拒绝都带 `manual_command` 且逐字等于
`runtime_teardown_command()`；enrollment 三态仍返回 `deployment.command`）。

## 5. 凭据扫描（收尾重跑）

- `scripts/scan_credentials.py` 已加**落盘前打码**（命中行真实值 → `***REDACTED***`），
  避免证据日志本身成为泄漏面。
- 全树重跑（`logs/credentials_scan.log`）：1471 文件 / 26.6 MB，`real_value_hits=24`，
  **全部落在 `docs/evidence/v12_w1_4/`**（W1-4 旧证据，属其它卡；lead 已在 main `6a7f3c8`
  脱敏，本分支基线早于该提交故仍见旧值，合入时保留 main 脱敏版）；
  **本卡改动面 0 命中**；`grep -cF` 真实密码值 = **0**。
- 作用域复核（`logs/credentials_scan_w26_scope.log`）：只扫本卡证据目录 → 19 文件 /
  362 KB，`pattern_hits=233`、`real_value_hits=0`（exit 0）。

## 6. 风险与交接

- **`:purge` 存在性判定是账本推断**，不是问 Node：Node 侧真实容器状态若与账本漂移
  （人工 `docker rm` / Node 重置），Console 可能多拦（保守）或漏拦（账本显示 deprovisioned
  但容器仍在）；W2-7 出参后应改为读 Node 上报。
- **deprovision 不改 `Runtime.status`**（设计 §5.2 保持 revoked）；状态收敛靠注销/Purge。
- **`reconcile_required` 允许重新发起 deprovision**（人工出口，与 W2-5 provision 同口径）。
- **新错误码需前端按码分支**：`DEPROVISION_PARAMS_INVALID`、`DEPROVISION_VOLUME_NOT_OWNED`、
  `RUNTIME_NOT_REVOKED`、`PURGE_FORCE_FORBIDDEN`、`RUNTIME_CONTAINER_PRESENT`。
- **W2-7（协议 payload 扩展）**：`control_client` 与 `plane` 是热点；本卡只在
  `plane._collect_operations` 加了 8 行 `elif deprovision`，热点冲突面小但需串行。
- **前端**：`:deprovision` 确认弹窗（action=`runtime.deprovision`，intent 与请求体同形）与
  purge 409 引导文案属前端卡；契约已就位（111/148）。
