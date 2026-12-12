# v1.2 F1 W2-7 工程日志：协议 payload 形式化 + 旧 Node NACK 降级

- **分支**：`v1.2/w2-7-protocol`，基线 `v1.2/w2-6-deprovision` @ `a71e0dd`
- **状态**：本地提交，未 push；`main`（`32d42f4`）未动
- **证据包**：`docs/evidence/v12_w27/`（README + logs + scripts）
- **设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2 / §5.4 / §6.1 / §7

## 1. 本卡解决什么

W2-2..W2-6 已把 Node Docker 能力、provisioner、Console provision/deprovision、多 Runtime
注册表落地，但**线协议**仍是隐式的：

1. provision 段的键白名单在 `node/provisioner.py`、`node/container_spec.py`、
   `console/services/provision_service.py` 三处各写一份；deprovision 段在
   `node/supervisor.py`、`console/services/deprovision_service.py` 两处各写一份。
   任何一处漏改都会出现「Console 放行、Node 拒绝」或反之。
2. Node 能力 `container_provision` 只在注册 / HELLO 上报，**心跳不报**；Console 心跳
   路径也不落库能力 —— 进程升级后要等下一次 HELLO 才能收敛。
3. 旧 Node 对 `provision` 的 NACK 是 `COMMAND_REJECTED`（pre-W2 的 `ALLOWED_ACTIONS`
   第一道闸），Console 原样落库成 `COMMAND_REJECTED`，前端拿不到
   `NODE_PROVISION_UNSUPPORTED`，也不知道「改用人工命令」该调哪个端点。
4. 控制面 `_collect_operations` 只做**顶层键**过滤；嵌套段（env/volumes/...）被写脏时
   会原样发给 Node（Node 拒绝，Operation 记 `COMMAND_REJECTED`），而且每 tick 重试。

## 2. 做法（与设计对齐）

### 2.1 唯一 schema：`shared/protocols/provisioning.py`

- 键白名单：`PROVISION_KEYS`（10）、`REQUIRED_PROVISION_KEYS`（7）、`ENV_KEYS`（9）、
  `LABEL_KEYS`（3，Node 自加 `provisioned_by`）、`VOLUME_KEYS`/`HEALTH_KEYS`/`INIT_KEYS`/
  `LIMIT_KEYS`、`DEPROVISION_KEYS`（3）、`ALLOWED_RESTART_POLICIES`。
- `validate_provision_section()`：未知顶层/嵌套键、缺必填、类型、镜像格式（复用
  `shared.protocols.images.validate_image`）、env 控制字符/长度、卷重名、chown 形状。
- `validate_deprovision_section()`：段缺省 = `{}`（保留 W2-4 幂等清理行为）、
  「给卷名不说删卷」拒绝（D8 歧义口径）。
- 历史模块的常量全部改为引用本模块：`node/container_spec.py`（ENV/CONTAINER_SPEC/
  VOLUME/LIMIT/RESTART_POLICY）、`node/provisioner.py`（PROVISION/HEALTH/INIT）、
  `node/supervisor.py`（DEPROVISION）、`console/services/*_service.py`（下发段白名单）。
  用例 `test_schema_constants_are_single_source` 断言逐字相等，防止再分叉。

### 2.2 Node 能力三处上报

- `node/control_client.py`：`NODE_CAPABILITIES` 改由 shared 提供；**心跳**载荷追加
  `capabilities`（此前只有注册与 HELLO）。
- `console/services/runtime_service.py`：Node 心跳若带 `capabilities` 则落库
  （共享解析：去重/截断 32/容错）；字段**缺失时不覆盖** —— 旧 Node 心跳不能清掉
  HELLO 刚写入的能力。

### 2.3 旧 Node NACK 降级（不崩 + 人工出口）

- `classify_rejection(operation_type, error_code, message)`：
  - `UNSUPPORTED_TYPE` → `NODE_PROVISION_UNSUPPORTED`（极老实现）；
  - `COMMAND_REJECTED` / `INVALID_PAYLOAD` + 词表命中（`动作不在白名单` /
    `unsupported_type` / `不支持该操作` …）→ 同上；
  - 进度路径没有 `error_code`，只认 `message` 以 `COMMAND_REJECTED` 开头 + 词表命中；
  - **只对 provision/deprovision 生效**，且镜像/归属/参数类真实错误保持原码。
- `manual_fallback()`：provision → `POST /api/v1/runtimes/{id}/enrollment`；
  deprovision → `runtime_teardown_command()`（默认只删容器，卷保留）。
- `console/control/plane.py::_apply_ack`：映射后写 `error_code` + `error_message`
  （含人工出口文案）+ `result_json.manual_fallback`（结构化，前端失败页可直接用）。
- `console/control/handlers.py::_handle_operation_progress`：`status=failed` 走同一映射；
  `operation_service.record_progress()` 新增可选 `error_code`，只随真正 failed 落库。

### 2.4 控制面白名单段校验

- `_collect_operations` 组装完 provision/deprovision 段后，用**同一份** shared schema
  再校验一次：脏段（未知嵌套键/类型坏）→ Operation 立即 `failed`
  （`PROVISION_PARAMS_INVALID` / `DEPROVISION_PARAMS_INVALID`），不下发、不逐 tick 重试。
- `node/control_client.py::_precheck` 同样先过 schema（Node 侧最终防线），
  未知键/缺必填在 ACK 前拒绝，错误消息带 schema 码。

## 3. 数字（证据见 `docs/evidence/v12_w27/README.md`）

| 项 | 数字 |
|---|---|
| 新增用例 | 42 passed |
| 基线红 | `a71e0dd` collection `ImportError: provisioning` |
| 变异 | 6/6 KILLED |
| 定向回归 | 388 passed / 2 skipped / 0 failed |
| PG 全量 | **2270 passed / 8 skipped / 0 failed**（2278 tests，1139.38s，JUnit failures=0） |
| 契约 | 111 paths / 148 operations；三副本同 sha256（与基线一致，本卡无 HTTP 面变更） |
| 凭据 | 改动面真实值 0 命中；全树仅既有 W1-4 证据发现 |

## 4. 交接 / 风险

- **W2-8 整体审查**：本卡把 `node/control_client.py`、`console/control/plane.py`、
  `console/control/handlers.py`、`console/services/operation_service.py` 都动了（热点），
  审查建议优先看：①旧 Node 词表是否会误伤真实错误；②脏段终结的失败码是否与前端约定一致；
  ③心跳能力落库的「存在才覆盖」语义。
- **迁移编号**：本分支沿用 `0016_operation_type_provision`；main 的 `0016` 是 `fa_nodes`
  列（OBS-N1）。合入/整合时需顺延（main 提交信息已注明「F1 operation_type 合入时顺延 0017」），
  本卡未改迁移，避免与 W2-1 的检查点冲突。
- **前端**：`NODE_PROVISION_UNSUPPORTED` 的失败页文案与 `manual_fallback` 展示属前端卡；
  契约无变化，无需重新生成类型。
