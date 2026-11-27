# v1.2 W2-4 证据包：多 Runtime 注册表 + 单容器回落 + 生命周期寻址

**分支** `v1.2/w2-4-multiruntime` @ `ad33083`（基线 `v1.2/w2-3-provisioner` @ `ab869c4`）
**本卡**：一 Node 多 Runtime 按 `runtime_id` 寻址容器；旧单容器配置路径回归绿；
`stop/start/restart/recreate/upgrade/rollback/deprovision` 各 Runtime 互不影响；
Label 不一致拒绝（防越权操作他人容器）。
**设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.5（容器注册表）、§7（旧单容器兼容）、
§8.2 证伪 5（Label 越权拒）。

---

## 1. 改动清单

| 文件 | 变更 |
|---|---|
| `node/runtime_registry.py`（新） | `runtime_id → {container, health_url, registered_at}` 持久化到 `<FA_NODE_STATE_DIR>/containers.json`：**原子替换**（tmp + `os.replace` + fsync）、创建即 `0600`（历史宽权限读取时自愈收紧）；`register/unregister` **先落盘再换内存**（写盘失败内存保持原状）；损坏 JSON / 版本不认识 / `node_id` 与本机不符 / 容器名重复绑定 / 非法名与非法 health URL 一律 `RuntimeRegistryError`（**fail-closed，绝不静默重置**）；只存寻址元数据（不存 env/token/路径） |
| `node/supervisor.py` | `SupervisorConfig` 增加可选 `registry` + `fallback_container_enabled`；新增 `ContainerTarget` 与 `resolve_target(runtime_id)` 三级寻址（注册表 → 单容器回落 → `RUNTIME_NOT_MANAGED`）；`stop/start/restart/recreate/upgrade/rollback/reconcile` 全部改为只操作解析出的那一个容器（容器名 + 健康 URL 同源）；**新增 `deprovision`**：`container_name` 必须与寻址结果逐字一致（防越权改名），`remove_volumes=true` 必须显式 `volume_names`（Console 二次确认），404 幂等成功，成功后清注册表绑定；`SupervisorConfig.from_env()` 显式空串 `FA_NODE_RUNTIME_CONTAINER` = 关闭回落（只认注册表） |
| `node/control_client.py` | 动作前 `resolve_target(runtime_id)` 并把**该容器**交给 `ensure_container_owned` 逐容器校验 Label（此前固定用单容器配置）；`deprovision` 走 `allow_missing`（已清理 = 幂等）；provision 成功后写注册表，**写盘失败 → `RUNTIME_REGISTRY_FAILED` + `requires_reconcile`（绝不谎报 succeeded）**；容量闸数据源改为注册表计数；`FA_NODE_ALLOWED_RUNTIMES` 语义扩为「静态名单 ∪ 注册表」；`NodeClientConfig.registry_path` 由 `FA_NODE_STATE_DIR` 派生（直接构造 = 纯内存，测试不写盘） |
| `node/ownership.py` | `ensure_container_owned(..., allow_missing=False) -> bool`（404 可判定为「不存在」而非错误，仅 deprovision 使用，错误面收敛表同步更新）；`is_runtime_allowed(..., registry_ids=...)` 白名单扩展 |
| `node/service.py` | HTTP 旁路 `/actions/{action}` 与 WSS 共用 `resolve_target`（不再无条件信任单容器配置；无 `FA_NODE_RUNTIME_ID` 时保持历史语义），执行时传入同一 target |
| `tests/test_v12_w24_runtime_registry.py`（新） | 37 例：注册表持久化/0600/凭据 0、损坏与串 Node fail-closed、重复绑定拒、两 Runtime `stop/start/restart/recreate` 隔离、注册表优先于回落、单容器回落回归、`RUNTIME_NOT_MANAGED`、Label 越权拒、deprovision 寻址/幂等/删卷确认、provision 写注册表/写失败上报、容量以注册表为准 |
| `tests/test_node_supervisor.py` | 动作白名单断言追加 `deprovision` |

未改前端、未改 Console、未改迁移（本卡无 DB 变更）。

## 2. 证伪（先红 → 绿）

- **先红**：把本卡新增用例拷进基线树 `ab869c4` 运行 → **collection error**
  （`ImportError: cannot import name 'CODE_REGISTRY_FAILED' from 'node.control_client'`），
  即旧代码不具备注册表/寻址能力（`logs/baseline_ab869c4.log`）。
- **后绿**：本卡 HEAD 上同组用例 **37 passed**
  （`logs/node_suites.log` 中 `tests/test_v12_w24_runtime_registry.py` 部分；node 六个套件合计
  **220 passed**）。
- `upgrade` / `rollback` 与 `recreate` 共用同一条 `resolve_target` → `target.container` 管线
  （代码里不再读 `self.config.container`），单 Runtime 语义由既有
  `tests/test_node_supervisor.py` / provisioner 套件覆盖；两 Runtime 隔离用
  `stop/start/restart/recreate` 四例证伪（卡要求的最小集 + restart）。

### 2.1 变异矩阵（10/10 全红，`SURVIVORS: []`）

| # | 注入缺陷 | 结果 | 被谁杀 |
|---|---|---|---|
| M1 | 寻址优先级反转（回落优先于注册表） | **KILLED**（13 failed） | 两 Runtime 隔离 + 注册表优先用例 |
| M2 | 单容器回落被禁用 | **KILLED**（1 failed） | 回落回归用例 |
| M3 | Label 校验忽略请求 runtime_id | **KILLED**（1 failed） | Label 越权拒用例 |
| M4 | deprovision 不校验 `container_name` 与寻址一致 | **KILLED**（1 failed） | deprovision 寻址越权用例 |
| M5 | 允许同一容器绑定多个 runtime | **KILLED**（1 failed） | 重复绑定拒用例 |
| M6 | 注册表损坏时静默重置为空表 | **KILLED**（1 failed） | fail-closed 用例 |
| M7 | provision 成功不写注册表 | **KILLED**（4 failed） | 注册表写入/容量/0600/端到端用例 |
| M8 | 注册表文件权限 0644 | **KILLED**（2 failed） | 0600 用例（含 provision 端到端） |
| M9 | 容量计数恒为 0（容量闸失效） | **KILLED**（4 failed） | 容量闸用例 |
| M10 | deprovision 后不清注册表绑定 | **KILLED**（3 failed） | deprovision 清理 / 幂等清陈旧绑定用例 |

原始：`logs/mutation_summary.json`、`logs/M*.log`；脚本 `scripts/mutate.py`（对 `ad33083`
逐条注入并跑 `tests/test_v12_w24_runtime_registry.py`）。

## 3. PG 全量矩阵

- 解释器：主仓 `.venv`；`PYTHONPATH=<本卡 worktree>`（worktree 无 .venv）。
- 数据库：测试服务器 `192.168.112.55` 的 `flashagent` 库（`secret/pg.env`），每用例独立 schema。
- 结果：**2133 passed / 8 skipped / 1 failed in 996.04s**（`tests=2142`，`logs/w24-full-pg.log`）。
- 唯一 failed = `test_openapi_contract_sync` 的**项目级副本**断言
  （`/opt/data/projects/flash-agent/backend/flash-agent-backend/docs/contracts/openapi.json`
  与 app spec 的 components 漂移）。**基线同红**：在深度 2 的基线 worktree `ab869c4`
  （`.worktrees/w24-base`，项目级路径解析到同一文件）单独跑该用例同样
  `1 failed, 1 passed`（`logs/preexisting_openapi_red_depth2.log`）。
  仓库内副本两侧都 PASS；本卡未改任何路由/schema（paths 集合断言在两侧都通过）。
  → **本卡 0 failed**。
- 8 skipped 均为既有条件跳过（如无 `pg_dump/pg_restore` 的备份链路）。

## 4. 凭据 0

- 改动面 7 文件扫描 `password|passwd|secret|token[=:]|api[_-]?key|PRIVATE KEY|Bearer|Authorization`
  （`credentials_scan.log`）：仅命中既有 env 读取（`FA_NODE_ENROLLMENT_TOKEN`，默认空）、
  测试里的越权输入 `file:///etc/passwd` 与假令牌常量名（`node-secret` / `TOKEN_VALUE` 随机串），
  **无任何明文凭据**。
- 注册表落盘内容经用例断言：每条只含 `runtime_id/container/health_url/registered_at`，
  provision payload 里的假 token **不出现**在 `containers.json`（`test_registry_file_contains_only_addressing_metadata`、
  `test_provision_registers_binding_and_runtimes_stay_independent`）。
- 证据日志对 `PG_OWNER_PASSWORD` 扫描命中 0。

## 5. 已知边界 / 交接

- **Node 侧只做寻址与本地注册表**：Console 侧的 `provision_service`/`:provision`/`:deprovision`
  端点与 `runtime_count` 选 Node 仍属 W2-5；协议/心跳字段（多 Runtime 上报）属 W2-7。
  本卡未改线协议，`HEARTBEAT` 仍只带 `container`（未加字段，避免跨版本契约漂移）。
- `deprovision` 的**删卷**二次确认由 Console 侧 `confirmation_service` 完成；Node 只要求
  `remove_volumes=true` 时显式给出 `volume_names`，且卷名仍过 `FA_NODE_VOLUME_PREFIX` 白名单。
- 历史人工创建的容器（如 compose 的 `flash-agent-runtime`）走**单容器回落**仍可 `stop/start/restart`；
  但 `deprovision` 会被后端 `validate_container_name` 的 `fa-` 前缀规则拒绝（Node 只删自己
  provisioning 出来的容器，人工容器由运维处理）——fail-closed 设计。
- `FA_NODE_VERIFY_LABELS=0` 仍是既有应急开关：关闭后不做 Label 校验（与 v1.1 同姿态），
  生产应保持默认开启。
- 注册表是**寻址索引**，不是容器真相源：容器被外部删除时绑定会陈旧，`deprovision`
  （404 幂等）或重新 `provision`（幂等对账）可收敛。

## 6. 复跑命令

```bash
# 定向用例（无需 PG）
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" \
  tests/test_v12_w24_runtime_registry.py -q

# node 六个套件
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" \
  tests/test_node_supervisor.py tests/test_node_security.py tests/test_control_protocol.py \
  tests/test_v12_node_provisioner.py tests/test_v12_node_docker_capability.py \
  tests/test_v12_w24_runtime_registry.py -q

# 变异矩阵
python docs/evidence/v12_w24/scripts/mutate.py     # 需主仓 .venv 与 ad33083

# PG 全量矩阵
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" -q
```

## 7. 本目录原始日志

| 文件 | 内容 |
|---|---|
| `logs/baseline_ab869c4.log` | 基线 `ab869c4` + 本卡用例 → ImportError（先红） |
| `logs/M1..M10_*.log` | 10 组变异各自的失败明细 |
| `logs/mutation_summary.json` | 变异矩阵机读汇总（`killed` 全 true） |
| `logs/node_suites.log` | node 六套件 220 passed |
| `logs/w24-full-pg.log` | PG 全量矩阵（2133 passed / 8 skipped / 1 pre-existing failed） |
| `logs/preexisting_openapi_red_depth2.log` | 基线同红复现（深度 2 worktree） |
| `logs/credentials_scan.log` | 凭据扫描 |
| `scripts/mutate.py` | 变异脚本 |
