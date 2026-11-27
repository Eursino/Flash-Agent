# v1.2 F1 W2-3 证据包 / 工程日志：provisioner 阶段编排 · 幂等 · 回滚 · 并发容量

- **卡**：`t_c4d3f744`（[v1.2][W2-3] F1 Node/provisioner.py 阶段编排幂等回滚）
- **分支**：`v1.2/w2-3-provisioner`，基 `6303c11`（`v1.2/w2-2-node-docker`：W2-1 迁移 0016 已就位 + W2-2 Docker 能力）
- **提交**：`8346364`（代码 + 50 例证伪用例）→ 本证据包
- **未 push、未改 main、前端零改动、无迁移改动**（迁移重编号是 lead 合并职责，见 lead 注记）
- **设计输入**：`docs/design/v1.2/01_node_provisioning.md` §5.1/§5.3/§6.1/§8.2；`docs/requirements_v1.2.md` D14

---

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `node/provisioner.py`（新，~1030 行） | 阶段编排、幂等对账、失败回滚、并发闸 + 容量闸、provision 对象深度白名单校验、`reconcile_required` 人工出口 |
| `node/backends.py` | `DockerApiBackend` / `NoopBackend` / `UnavailableBackend` 新增 `list_managed_containers()`（`GET /containers/json?all=1&filters={"label":["com.flashagent.managed=true"]}`），作为容量闸数据源（只读） |
| `node/supervisor.py` | `ALLOWED_ACTIONS` 放行 `provision`；`_validate` 校验 `provision` 对象 + `runtime_id`（顶层 `image` 仍禁止透传）；`execute("provision")` 显式 `CommandRejected`（执行在 Provisioner，避免两套编排漂移） |
| `node/control_client.py` | `_precheck` 对 provision 做 payload 白名单校验（非法 → `COMMAND_REJECTED`，不发 ACK）；`_execute` 路由到 `Provisioner`，阶段事件/终态复用既有 `OPERATION_PROGRESS` 格式；HELLO/enroll 能力追加 `container_provision` |
| `tests/test_v12_node_provisioner.py`（新） | 50 例：阶段事件齐全 / 失败回滚无残留容器卷保留 / 重复 provision 幂等 / 并发容量 / 白名单 fail-closed / 凭据 0 / 控制面接线 |
| `tests/test_node_supervisor.py` | `/actions` 白名单断言加 `provision`（契约随本卡扩展，唯一改动点） |

## 2. 关键口径（实现 ↔ 设计）

### 2.1 阶段序列（每阶段一条 `OPERATION_PROGRESS`，Console 按 sequence 落 `fa_operation_events`）

```
accepted → image_present [→ image_pulling] → volume_preparing → volume_initializing
  → container_creating → container_starting → health_checking → online
失败终态：failed            （确定性失败，已回滚）
不确定终态：reconcile_required（附 manual_commands）
```

- `PHASE_ORDER` 是成功路径的固定序列常量（用例断言「阶段事件齐全」）。
- **D14 默认不 pull**：`image_pull_policy=Never` 时不发 `image_pulling`，`image_present`
  一条事件说明「本地镜像已存在（Never，不 pull）」；只有 `IfNotPresent/Always` 真发生
  pull 时才追加 `image_pulling`（用例 `test_pull_is_optional_*` 覆盖）。
- **上线语义**：`online` = 容器已启动且健康；结果 `details.awaiting_registration=true`，
  `Runtime.status=online` 仍由 Runtime 自己带 `FA_ENROLLMENT_TOKEN` 注册 + 心跳决定
  （设计 §4.1 口径 1）。Node 不做 Console 注册调用。
- 幂等重放时中间阶段以 `status="skipped"` 上报，序列仍是完整 8 段（Console 事件流不缺段）。

### 2.2 幂等对账（设计 §5.3，入口先 inspect）

| 现状 | 行为 | 错误码 |
|---|---|---|
| 容器不存在 | 正常创建 | — |
| 存在 + 归属/镜像一致 + running | 直接 `succeeded`（`details.idempotent=true, replayed=true`），**不重复 create** | — |
| 存在但归属不符 | 拒绝覆盖，容器不被改动 | `PROVISION_LABEL_CONFLICT` |
| 存在但镜像不符 | 拒绝替换（提示 recreate/upgrade） | `PROVISION_IMAGE_CONFLICT` |
| 存在 + 一致 + stopped | 恢复路径：仅 `start + health`，不重建 | 失败 → `PROVISION_HEALTH_TIMEOUT` |
| inspect 不可达 / 超时 / 未知异常 | 先尝试回滚收敛；仍不可判定 → `reconcile_required` | `PROVISION_UNKNOWN` |

`reconcile_required` 的 `details.manual_commands` 固定给出：`docker inspect <name>`、
`docker ps -a --filter name=<name>`、Console 重试 provision（幂等）、
`POST /runtimes/{id}/enrollment` 人工命令回退、`docker rm -f <name>`（确认残留后）。

### 2.3 失败回滚（设计 §5.1 / §6.1）

- `container_creating` 之后任一阶段失败 → `remove_container(force=True, remove_volumes=False)`：
  **无残留容器、数据卷保留**（用例断言 `backend.removed == [(name, True, False)]` 且
  `volume_names` 仍在）。
- `volume_preparing` 阶段失败 → 只删**本次新建**的卷（已存在的卷不动，
  `details.volumes_retained=false`）。
- 回滚本身失败 → 升级为 `reconcile_required` + `manual_commands`（不谎报“已清理”）。
- 确定性失败一律 `failed`；只有结果不可判定才 `reconcile_required`。

### 2.4 并发 / 容量（设计 §6.1）

- **单 Node 同时 1 个 provisioning**：`asyncio.Lock`，等待超时（`FA_NODE_PROVISION_LOCK_WAIT_SECONDS`，
  默认 30s）→ `PROVISION_IN_PROGRESS`，第二个请求零副作用。
- **容量**：受管 Runtime 容器数（`com.flashagent.managed=true`，统计排除目标 runtime 自身）
  ≥ `FA_NODE_MAX_RUNTIMES`（默认 3）→ `PROVISION_CAPACITY_EXCEEDED`，在**任何写操作之前**拒绝。
- 统计失败 → `PROVISION_CAPACITY_CHECK_FAILED`（fail-closed，不猜容量）。
- `capacity_source` 可注入（W2-4 的 Runtime 注册表接入点），缺省用后端 `list_managed_containers()`。

### 2.5 安全边界

- `provision` 对象未知键一律拒绝（`privileged/cap_add/binds/cmd/...` 落到「未知键」）；
  `health`/`init` 段各自白名单（`init` 只允许 `chown: uid:gid`，命令由 Node 生成）。
- 继承 W2-2：镜像引用 + 仓库前缀、网络白名单（host/none/bridge/default 拒绝）、具名卷前缀、
  Label 与 `expected_labels(node_id, runtime_id)` 完全一致（create 时再复核一次）。
- **凭据 0**：`FA_ENROLLMENT_TOKEN` 值不进入阶段消息 / 结果 details / 日志（用例用假令牌
  `TOKEN_VALUE` 在 `result.as_dict()`、阶段消息、logger 调用、WSS wire 四处断言均不出现）。

## 3. 证据：基线红 → 修复绿

```
$ cd <base worktree @ 6303c11> && pytest -o addopts="" tests/test_v12_node_provisioner.py -q
E   ModuleNotFoundError: No module named 'node.provisioner'
1 error in 0.38s                                   # exit=2（基线红，collection error）

$ cd <worktree @ 8346364> && pytest -o addopts="" tests/test_v12_node_provisioner.py -q
50 passed, 1 warning in 2.65s                      # exit=0
```

## 4. 定向回归 + 基线对照

同一组套件（node 安全/监督/升级/TLS/控制协议/信封/镜像 tag + 本卡 50 例），PG 真库：

```
本卡 @8346364：1 failed, 237 passed, 1 skipped in 26.10s
基线 @6303c11：1 failed, 187 passed, 1 skipped in 23.54s
```

唯一 failed 均为 `test_node_docker_tls_deploy.py::test_ready_reports_degraded_when_tls_material_broken`
—— **caplog 全局顺序依赖**（单独跑 11 passed；基线同红），属 W2-1 已记录的同类既有问题，
非本卡引入（`related_regression.log` / `base_related_regression.log` 逐字对照）。

## 5. 证据：变异探针（去掉检查 → 定向用例必须变红）

在 `8346364` 的隔离 worktree 逐条替换源码锚点，跑本卡 50 例后立即 `git checkout` 还原：

| 变异 | 结果 |
|---|---|
| M1 失败不回滚容器（跳过 `remove_container`） | **KILLED**（4 failed） |
| M2 关闭幂等/冲突对账（不调 `_handle_existing`） | **KILLED**（5 failed） |
| M3 关闭容量闸 | **KILLED**（3 failed） |
| M4 建卷阶段失败不清理本次新建卷 | **KILLED**（1 failed） |
| M5 丢掉 `health_checking` 阶段事件 | **KILLED**（6 failed） |
| M6 把 payload env（含假 token）写日志 | **KILLED**（1 failed） |
| M7 并发闸失效（`asyncio.Lock` → 空锁） | **KILLED**（1 failed） |

`MUTATION_FAILURES=0`，7/7 全红（`mutation.log`）。

## 6. PG 全量矩阵

- 本卡 `@8346364`，隔离 worktree（`PYTHONPATH=<worktree>`，解释器为主仓 `.venv`），
  测试服务器 `192.168.112.55` 的 `flashagent` 库，每用例独立 schema：
  **2096 passed / 8 skipped / 1 failed in 972.84s**（`tests=2105`）。
- 唯一 failed 是 `test_openapi_contract_sync` 的**项目级副本**断言
  （`/opt/data/projects/flash-agent/docs/contracts/openapi.json`），**基线 @6303c11 同红**
  （深度 2 worktree 对照，`preexisting_openapi_red.log`）；仓库内副本两侧都通过。
  本卡未改任何路由/schema。→ **本卡 0 failed**。
- 8 skipped 均为既有条件跳过（无 `pg_dump/pg_restore` 的备份链路等）。

## 7. 凭据扫描

改动面（6 文件）扫描 `password|passwd|secret|token[=:]|api[_-]?key|PRIVATE KEY|Bearer|Authorization`：
仅命中测试用例里的假令牌常量名（`TOKEN_VALUE` 为随机串，非真实凭据）、
`file:///etc/passwd`（越权 URL 用例输入）与 `control_client` 既有 `FA_NODE_ENROLLMENT_TOKEN`
环境读取（空默认，无值）。**无任何明文凭据、令牌、密钥**（`credentials_scan.log`）。

## 8. 已知边界 / 交接 W2-4

- **多 Runtime 注册表**（`runtime_containers` / `containers.json` / `container_for(runtime_id)` /
  生命周期按 runtime 寻址 / `FA_NODE_ALLOWED_RUNTIMES` 语义扩展）属于 W2-4；本卡只做
  provisioning 编排与容量统计，注册表可通过 `Provisioner(capacity_source=...)` 注入。
- `deprovision`（`remove_volumes` 二次确认）不在本卡；`remove_container`/`remove_volume`
  能力与错误码已由 W2-2 提供。
- Supervisor 只做动作放行 + `provision` 对象形状校验，深度白名单集中在 Provisioner
  （设计 §4.4 表格的“控制面路由到 provisioner”口径；避免两份校验逻辑漂移）。
- `image_present` / `image_pulling` 两阶段语义见 §2.1：Console 侧消费阶段事件时需要容忍
  `image_pulling` 只在真 pull 时出现。

## 9. 复跑命令

```bash
# 定向用例（无需 PG）
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" \
  tests/test_v12_node_provisioner.py -q

# 全量 PG 矩阵
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_DB_DIALECT=postgres
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd <worktree> && PYTHONPATH=$PWD <backend-venv>/bin/python -m pytest -o addopts="" -q \
  --junitxml=var/test-evidence/w23-full.xml
```

## 10. 本目录原始日志

| 文件 | 内容 |
|---|---|
| `targeted.log` | 本卡 50 例定向（8346364，50 passed） |
| `baseline_red.log` | 6303c11 基线红（`ModuleNotFoundError: node.provisioner`） |
| `mutation.log` | 7 组变异逐条 KILLED（`MUTATION_FAILURES=0`） |
| `related_regression.log` | 本卡定向回归（1 failed 既有 caplog / 237 passed / 1 skipped） |
| `base_related_regression.log` | 基线同套件对照（同 1 failed / 187 passed，证 pre-existing） |
| `pg_matrix.log` / `pg_matrix.xml` | PG 全量矩阵（2096 passed / 8 skipped / 1 pre-existing failed） |
| `preexisting_openapi_red.log` | 项目级契约副本漂移：本卡与基线同红 |
| `credentials_scan.log` | 凭据扫描（0 真实凭据） |
