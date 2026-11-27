# 工程日志：v1.2 F1 W2-4 —— 多 Runtime 注册表 + 单容器回落 + 生命周期寻址

- **日期**：2026-11-27
- **分支**：`v1.2/w2-4-multiruntime`（基线 `v1.2/w2-3-provisioner` @ `ab869c4`，未 push，`main` 未动）
- **设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.5 / §7 / §8.2-5
- **证据包**：`docs/evidence/v12_w24/`（README + PG 矩阵 + 10 组变异 + 凭据扫描）

## 1. 要解决的问题

W2-1/2/3 之后 Node 已经能 provisioning，但**生命周期仍假设「一个 Node 只有一个容器」**：
`SupervisorConfig.container` / `health_url` 是单值，`control_client._execute` 做归属校验时
固定用 `self.supervisor.config.container`。一旦 Console 在同一 Node 上 provision 出第二个
Runtime，`stop/start/restart/recreate/upgrade/rollback/deprovision` 会打到错误容器（或直接
inspect 404），且无法用「越权」以外的理由解释。本卡按 D4 的裁决（允许一 Node 多 Runtime）
补齐**按 runtime_id 的寻址层**，同时保证旧单容器部署行为逐字不变。

## 2. 关键决策

1. **寻址优先级 = 注册表 → 单容器回落 → 拒绝**（设计 §4.5 原文）：
   注册表是「本 Node 自己 provision 出来的 Runtime」，回落是 v1.1 的人工部署兼容路径。
   「都无」时抛 `RUNTIME_NOT_MANAGED`（`CommandRejected`），**不猜**默认容器名 —— 猜错就是
   操作用户别的 Runtime。
2. **注册表 fail-closed 而不是自愈成空表**：`containers.json` 损坏/串 Node/重复绑定/非法名
   一律 `RuntimeRegistryError`。静默重置的代价是「容器还在跑、Node 却再也找不到它」，
   比启动失败更糟（且会掩盖运维事故）。写盘用 tmp + `os.replace` + fsync，**先落盘再换内存**，
   失败时内存保持原状，调用方能把失败如实上报。
3. **注册表只存寻址元数据**：`runtime_id / container / health_url / registered_at`。
   env、`FA_ENROLLMENT_TOKEN`、目录路径一律不入盘（凭据只在 Console → Node → 容器 env 链路上）。
4. **健康 URL 用 provisioning 时的登记值，缺省按容器名派生**（`http://<容器>:8080/health`）：
   provision 允许 Console 指定 health.url（自定义端口/路径），丢了它就会探到错误地址；
   而回落路径继续用 `FA_NODE_RUNTIME_HEALTH_URL`（旧行为）。
5. **deprovision 的两个「防越权」硬约束**：
   - 下发的 `container_name` 若存在，必须与 runtime_id 的寻址结果**逐字一致**；
   - `remove_volumes=true` 必须显式 `volume_names`（删卷二次确认在 Console，Node 不替它决定）。
   Label 校验仍在 `control_client` 里逐容器执行；容器已不存在时 `allow_missing` 让语义变成
   「幂等成功」，但仍不碰任何容器。
6. **`FA_NODE_ALLOWED_RUNTIMES` 扩为「静态名单 ∪ 注册表」**：静态 env 无法预知 Console 动态
   生成的 runtime_id；注册表条目只能来自经过 Console 设备凭据校验的 provision，且每条仍要过
   归属 Label 校验，因此不构成新的越权面；注册表为空时行为与旧版一致。
7. **容量闸数据源改为注册表计数**（设计 §4.5）：受管 Runtime 数 = 注册表条目数，与
   「本 Node 自己创建过什么」同口径；外部删除容器导致的陈旧绑定由 deprovision/reconcile 收敛。

## 3. 实现要点（文件级）

| 文件 | 要点 |
|---|---|
| `node/runtime_registry.py`（新，~420 行） | `RuntimeRegistry`：`register/unregister/container_for/count/ids/snapshot/reload`；原子持久化、0600、线程锁、`MAX_BINDINGS=256` 防御；`RUNTIME_ID_PATTERN` 与 provisioning 侧同文法 |
| `node/supervisor.py` | `ContainerTarget` + `resolve_target()`；所有动作方法改为 `target` 参数（容器名/健康 URL 同源）；`_validate` 增加 deprovision 形状白名单（未知键/布尔/卷数组/删卷需卷名/容器名一致）；`deprovision` 实现（404 幂等、逐卷删、清绑定、卷失败仍如实 failed） |
| `node/control_client.py` | 动作前解析 target 并校验该容器 Label；provision 成功写注册表（写失败 → `RUNTIME_REGISTRY_FAILED` + `requires_reconcile`）；`capacity_source=registry.count`；`registry_path` 从 `FA_NODE_STATE_DIR` 派生（直接构造 = 内存态，测试不写仓库） |
| `node/ownership.py` | `ensure_container_owned(..., allow_missing)` 返回「容器是否存在」；`is_runtime_allowed(..., registry_ids)` |
| `node/service.py` | HTTP 旁路复用 `resolve_target`，与 WSS 同一套寻址/归属语义 |

## 4. 验证（真实输出）

- **先红**：基线 `ab869c4` + 本卡用例 → `ImportError`（`CODE_REGISTRY_FAILED` 不存在），
  即旧代码不具备该能力。
- **后绿**：本卡新增 **37 例全绿**；node 相关六个套件 **220 passed**。
- **变异矩阵 10/10 全红**（寻址优先级反转 / 回落禁用 / Label 忽略 runtime / deprovision 名
  不一致不校验 / 重复绑定允许 / 损坏静默重置 / provision 不写注册表 / 权限 0644 / 容量计数恒 0 /
  deprovision 不清绑定），`SURVIVORS: []`。
- **PG 全量矩阵**：**2133 passed / 8 skipped / 1 failed**（996s）。唯一 failed 是
  `test_openapi_contract_sync` 的项目级副本漂移，**基线 `ab869c4` 同红**
  （深度 2 worktree 复现，`logs/preexisting_openapi_red_depth2.log`）；仓库内副本两侧都通过。
  → 本卡 **0 failed**。
- **凭据 0**：改动面扫描无明文凭据；`containers.json` 内容经断言只含寻址元数据，假 token
  不出现在落盘文件；证据日志对 PG 密码命中 0。

## 5. 风险与边界

- 注册表是**寻址索引**不是容器真相源：外部 `docker rm` 后绑定会陈旧，需 `deprovision`
  （404 幂等清理绑定）或重新 `provision`（幂等对账）收敛。
- `deprovision` 只删 Node 自己 provision 的容器（后端 `fa-` 前缀规则）；compose 人工容器
  `flash-agent-runtime` 仍可走回落的 `stop/start/restart`，但不会被 Node 删除。
- `FA_NODE_VERIFY_LABELS=0` 应急开关仍可完全跳过 Label 校验（与 v1.1 同姿态），生产保持开启。
- 心跳/`/ready` 仍是单容器表述（`container`），多 Runtime 上报字段与 Console 侧
  `provision_service`/`:provision`/`:deprovision` 分别在 **W2-7** 与 **W2-5**，本卡未改线协议。

## 6. 交接

- W2-5（Console provision_service）：Node 侧已能接收 `deprovision`（payload
  `{"deprovision": {"container_name"?, "remove_volumes", "volume_names"}}`），
  `provision` 成功后 Node 自动登记 runtime_id；Console 侧只需按 runtime_id 下发即可。
- W2-7（协议扩展）：若要在 HEARTBEAT/Node 列表暴露 `runtime_ids/runtime_count`，
  数据源用 `registry.ids()` / `registry.count()`（已在 `NodeControlClient.registry` 上可用）。
