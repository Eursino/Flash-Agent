# v1.2 W2-7 证据包：协议 payload 形式化 + 旧 Node NACK 降级 + 控制面白名单段

**分支** `v1.2/w2-7-protocol`（基线 `v1.2/w2-6-deprovision` @ `a71e0dd`，未 push，`main` 未动）
**本卡**：F1 后端最后一卡，把 provisioning 的**线协议**从「四处各写一遍的常量」收敛成
`shared/protocols/provisioning.py` 一份 schema，补齐 Node 能力三处上报（注册/HELLO/心跳）、
旧 Node NACK → `NODE_PROVISION_UNSUPPORTED` + 人工回退的**完整闭环**，并在控制面下发前
再做一次白名单段校验（脏段终结，不逐 tick 重试）。
**设计输入**：`docs/design/v1.2/01_node_provisioning.md` §4.2（payload）/§5.4（错误码）/
§7（旧 Node 兼容）/§6.1（Node 最终防线）。

---

## 1. 改动清单

| 文件 | 变更 |
|---|---|
| `shared/protocols/provisioning.py`（新，约 470 行） | **唯一 schema**：provision/deprovision 段键白名单（顶层 + env/labels/volumes/health/init/limits）、必填键、类型/字符集/镜像格式约束；Node 能力名单与 `normalize_capabilities()`；设计 §5.4 错误码全表；`classify_rejection()`（旧 Node NACK 映射）与 `manual_fallback()` / `rejection_message()`（人工回退出口，deprovision 复用 `enrollment.runtime_teardown_command`） |
| `node/control_client.py` | 能力清单改由 shared 提供；**心跳**载荷增加 `capabilities`（与注册/HELLO 同源）；`_precheck` 对 provision/deprovision 先过共享 schema（未知键/类型/缺必填在 ACK 前拒绝） |
| `node/container_spec.py` / `node/provisioner.py` / `node/supervisor.py` | `ENV_KEYS` / `CONTAINER_SPEC_KEYS` / `PROVISION_KEYS` / `HEALTH_KEYS` / `INIT_KEYS` / `VOLUME_KEYS` / `LIMIT_KEYS` / `DEPROVISION_KEYS` 全部改为引用 shared（不再各自维护一份） |
| `console/services/provision_service.py` / `deprovision_service.py` | 段白名单与能力常量改为 shared 同源；`node_capabilities()` 用共享解析（截断/去重/容错一致） |
| `console/services/runtime_service.py` | Node 心跳落库 `capabilities`；**旧 Node 心跳不带该字段时不清空**已有能力 |
| `console/control/plane.py` | ① `_apply_ack` 拒绝路径：旧 Node NACK → `NODE_PROVISION_UNSUPPORTED` + 人工出口（`error_message` + `result_json.manual_fallback`），真实参数错误不降级；② 下发前 `validate_section()`，脏段直接 `failed`（`PROVISION_PARAMS_INVALID` / `DEPROVISION_PARAMS_INVALID`），不发给 Node、不逐 tick 重试 |
| `console/control/handlers.py` + `console/services/operation_service.py` | `OPERATION_PROGRESS` 的 `status=failed` 路径做同一套旧 Node 映射；`record_progress()` 新增可选 `error_code`（只随真正 failed 落库） |
| `tests/test_v12_w27_protocol_payload.py`（新） | 42 例（见 §2） |
| `docs/contracts/openapi.json` | 重导出：**无 HTTP 面变更**（111 paths / 148 operations，sha256 与基线一致 `cd38cdb2…663e`） |

未改前端、未改数据库迁移、未改部署脚本。

## 2. 用例覆盖（42 passed）

| 组 | 用例 |
|---|---|
| schema 单一来源 | `PROVISION_KEYS` / `DEPROVISION_KEYS` / `ENV_KEYS` 在 4 个历史模块与新 schema **逐字相等**；能力常量包含 `container_provision`；`normalize_capabilities` 去重/截断（32）/容错（非列表、非字符串） |
| provision 形状 | 规范段通过；未知顶层键、未知 env/label/volume/health/init/limits 键、重复卷名、缺必填、非法 restart_policy、env 控制字符 → `PROVISION_PARAMS_INVALID`；`latest`/裸引用 → `PROVISION_IMAGE_REJECTED` |
| deprovision 形状 | 段缺省 = `{}`（默认保留卷，W2-4 行为不变）；「给卷名不说删卷」拒绝；未知键/非布尔/非数组/非字符串元素拒绝 |
| 旧 Node 分类 | `UNSUPPORTED_TYPE`、`动作不在白名单: provision/deprovision`、`不支持该操作`、已映射码 → `NODE_PROVISION_UNSUPPORTED`；镜像/归属等真实错误、非容器操作 → 不降级；人工回退含 enrollment 端点 / `docker rm -f` 模板 |
| 能力上报 | 注册请求体能力 = `NODE_CAPABILITIES`；假 WSS 驱动真实 `_connect_once`：HELLO + 心跳载荷都含 `container_provision`；Console 心跳落库能力；旧 Node 心跳不带字段不清空 |
| 降级闭环（ACK） | `UNSUPPORTED_TYPE` / `COMMAND_REJECTED` 两条 → Operation `failed` + `NODE_PROVISION_UNSUPPORTED` + `error_message` 含 `/enrollment` + `result_json.manual_fallback`；deprovision 版本带清理命令；真实错误保持原码且无 manual_fallback |
| 降级闭环（进度） | `OPERATION_PROGRESS(status=failed, message="COMMAND_REJECTED: 动作不在白名单")` → 同一映射（结构化 `error_code` 落库） |
| 控制面白名单段 | provision 段键集合 == schema 全集且能被同一 schema 接受、下发时注入令牌、顶层 `image` 仍禁；篡改 `env.FA_UNKNOWN` → 不下发 + `failed/PROVISION_PARAMS_INVALID`；deprovision 默认段 `{"remove_volumes": false}` 完整透传，篡改 `remove_volumes="yes"` → `failed/DEPROVISION_PARAMS_INVALID` |
| Node 入口闸 | `_precheck` 对 provision 未知 env 键 / 顶层 `cmd`、deprovision 未知键 → `COMMAND_REJECTED` 且消息带 schema 错误码；deprovision 缺省段仍放行（不破坏 W2-4 幂等清理） |

## 3. 先红 → 后绿

- **先红**：把本卡用例拷进基线树 `a71e0dd`（scratch worktree）→ collection error
  `ImportError: cannot import name 'provisioning' from 'shared.protocols'`
  （`logs/baseline_a71e0dd.log`）。
- **后绿**：本卡 HEAD 上同文件 **42 passed**（`logs/w27_suite.log`）。
- 定向回归（含前序 W2 全套、控制协议、Node 安全/监督、契约两副本、SEC-005 审计静态门禁）：
  **388 passed / 2 skipped / 0 failed**（`logs/regress_batch.log`）。

### 3.1 变异矩阵（6/6 全红，`SURVIVORS: []`）

脚本 `scripts/mutate_w27.py`（逐条文本注入 → 只跑本卡用例 → `git checkout --` 还原；
原始 `logs/mutation_*.log`、汇总 `logs/mutation_matrix.log` / `mutation_summary.json`）。

| # | 注入缺陷 | 结果 |
|---|---|---|
| M1 | 心跳不再上报 `capabilities` | KILLED（1 failed） |
| M2 | `classify_rejection()` 恒返回 None（旧 Node 不降级） | KILLED（14 failed） |
| M3 | 共享 schema 不再拒绝未知键 | KILLED（10 failed） |
| M4 | 控制面下发前不再校验段形状 | KILLED（2 failed） |
| M5 | Console 心跳不再落库 Node 能力 | KILLED（1 failed） |
| M6 | Node `_precheck` 不再做共享 schema 闸 | KILLED（2 failed） |

## 4. PG 全量矩阵

- 解释器：主仓 `.venv`；验证树 `<scratch>/w27_verify1/backend/flash-agent-backend`
  （`git archive HEAD` 导出 + 新契约放到 `<scratch>/w27_verify1/docs/contracts/openapi.json`），
  与真实仓库布局同构 —— 否则 `test_openapi_contract_sync` 的「项目级副本」在 worktree 里
  会解析到主仓 main 的陈旧副本（W2-6 同口径教训）。
- 数据库：测试服务器 `192.168.112.55` 的 `flashagent` 库（`secret/pg.env`），每用例独立 schema。
- **结果**：**2270 passed / 8 skipped / 0 failed in 1139.38s**（`tests=2278`，
  `logs/pg_matrix.log` + `pg_matrix.xml`；JUnit：`tests=2278 failures=0 errors=0 skipped=8`）。
  8 skipped 均为既有环境条件跳过（无 `pg_dump/pg_restore`、64 位平台符号位用例），与 W2-6 同集合。

## 5. 契约副本

| 副本 | sha256 | paths / operations |
|---|---|---|
| `backend/flash-agent-backend/docs/contracts/openapi.json`（仓库副本） | `cd38cdb2…663e` | 111 / 148 |
| `docs/contracts/openapi.json`（项目级，前端依赖） | `cd38cdb2…663e` | 111 / 148 |
| `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`（前端镜像） | `cd38cdb2…663e` | 111 / 148 |

本卡无 HTTP 面变更（无新路由/schema），重导出后三副本字节级一致且与基线相同
（`logs/contract_hashes.log`）。前端镜像未改动（属前端卡域）。

## 6. 凭据扫描

- `scripts/scan_credentials.py`（复制 W2-6 版本，支持多路径）：模式面 + **真实值面**
  （`secret/*.env` 的 PASSWORD/SECRET/TOKEN/API_KEY/PRIVATE 取值 + PG 连接串），
  命中行落盘前打码。
- **本卡改动面**（11 个代码文件 + 本卡测试 + 本卡证据目录 + 契约）：27 文件 / 878 KB，
  `pattern_hits=389`（均为字段名/标识符），**`real_value_hits=0`，exit 0**
  （`logs/credentials_scan_w27_scope.log`）。
- 全树扫描（`logs/credentials_scan.log`）：1488 文件 / 26.8 MB，`real_value_hits=24`，
  全部落在 `docs/evidence/v12_w1_4/`（v1.2 W1-4 证据，基线早于 main `6a7f3c8` 脱敏提交，
  **非本卡引入**；合入时保留 main 的脱敏版，与 W2-6 §7 同一发现项）。

## 7. 数字汇总

| 项 | 数字 |
|---|---|
| 本卡用例 | **42 passed** |
| 基线红 | collection `ImportError`（`a71e0dd`） |
| 变异 | **6/6 KILLED**（`SURVIVORS: []`） |
| 定向回归 | **388 passed / 2 skipped / 0 failed** |
| PG 全量矩阵 | **2270 passed / 8 skipped / 0 failed**（2278 tests，1139.38s，JUnit `failures=0 errors=0`） |
| 契约 | 111 paths / 148 operations，三副本同 sha256 `cd38cdb2…663e`（与基线一致） |
| 凭据 | 改动面 0 命中（真实值面）；全树仅既有 W1-4 证据发现 |

## 8. 口径与偏离（审查重点）

1. **旧 Node 的实际 NACK 形态**：卡面写 `UNSUPPORTED_TYPE`；pre-W2 代码实际是
   `COMMAND_REJECTED` +「动作不在白名单: provision」（`ALLOWED_ACTIONS` 第一道闸）。
   本卡**两种都映射**，并额外覆盖「先 ACK 后回 failed 进度」的进度路径；映射词表刻意
   收窄（`动作不在白名单` / `unsupported_type` / `不支持该操作`），避免把
   「镜像仓库不在白名单」「后端不支持 Label 校验」这类**可修复错误**误判成 Node 太旧。
2. **`NODE_PROVISION_UNSUPPORTED` 也用于 deprovision**：设计 §5.4 把它定义为「Node 未声明
   `container_provision` 能力」，与操作类型无关；deprovision 的拒绝同样走该码，
   人工出口换成清理命令（`runtime_teardown_command`）。
3. **控制面脏段终结**：库里 `request_json` 被写坏（未知嵌套键/类型不符）时，
   本卡让 Operation 直接 `failed`（错误码来自 schema），而不是继续 `continue` 重试 ——
   否则会每 tick 刷一条事件且永远不收敛。缺段（`node_payload` 返回 None）仍保持
   「本 tick 不下发」的既有语义（参数缺失可能是令牌暂时未就绪）。
4. **`record_progress` 新增可选 `error_code`**：为进度路径保留结构化失败码；不传时行为
   与旧版完全一致（其它 Operation 类型不受影响）。
5. **心跳能力落库是「存在才覆盖」**：旧 Node 心跳没有 `capabilities` 字段，
   不能用空值清掉 HELLO 刚写入的能力，否则 Console 会在两 beat 之间误判「旧 Node」。
