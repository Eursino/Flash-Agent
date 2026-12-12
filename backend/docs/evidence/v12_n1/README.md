# v1.2 OBS N1：Console nodes 出参透出 `docker_tls`/`degraded`（证据包）

来源：`t_566941c3`（B2 闭环复验）缺陷 **N1（P2）**，报告 `docs/evidence/v12_f1_env/b2_reverify.md` §3。

- 分支：`v1.1.2/fix-n1`（基线 `main@d13db76`，提交 `4fc8892`；未 push、未改 main）
- 范围：Console 出参 + Node 上报字段。**未改 Docker 后端行为**（容器动作语义零变化）
- 缺陷原文：部署构建 `d13db76b` 的 `GET /api/v1/nodes` 出参没有 `docker_tls`/`degraded`
  （`NodeOut` 未定义、`/openapi.json` 亦无），node 的 TLS 后端状态只能在 node 容器内
  `/ready` 看到；注册/心跳上报的 `capabilities` 是硬编码
  `["docker_api","supervisor","labels"]`（`node/control_client.py:189,237`），即使
  `FA_NODE_DOCKER_API`/证书缺失也照报 → 不能作为「Docker 后端就绪」的证据。

## 1. 修法

### 1.1 Node 侧上报（`node/backends.py`、`node/control_client.py`）

| 变更 | 说明 |
|---|---|
| `node_capabilities(backend)`（新增） | `capabilities` 的**唯一事实源**：`docker_api` 只在后端确实能执行容器动作时上报（`resolve_backend()` 未退化成 `UnavailableBackend`）。TLS 是否就绪不参与能力判定 —— 由 `docker_tls` 表达，两者合起来才是完整证据 |
| `docker_tls_summary(backend)`（新增） | 复用 `/ready` 的 `docker_tls_report`，只做四件事：枚举校验、布尔强转、文本截断（500）、URL 脱敏（`redact_urls`） |
| 注册 / HELLO / 心跳 | 三条链路都携带 `docker_tls`（`_telemetry_payload()` 共享，心跳单发摘要） |
| 脱敏 | `error`/`detail` 出容器前过 `shared.protocols.urls.redact_urls`：`missing` 态的 detail 会回显 `FA_NODE_DOCKER_API` 地址，`user:pass@` 与查询串一律抹掉 |

### 1.2 Console 采集与出参（`console/services/node_telemetry_service.py` 等）

| 变更 | 说明 |
|---|---|
| 迁移 `0016_node_docker_tls` | `fa_nodes.docker_tls_json`（可空 `jsonb`，`CHECK (... IS NULL OR jsonb_typeof = 'object')`）；可空 = 历史行「未上报」无需回填 |
| `node_telemetry_service`（新增） | 收敛（state 必须命中 `ok/not_configured/missing/error`；超长截断；非法形状告警丢弃）+ 落库 + 出参视图；`degraded` 由服务端复算（`missing`/`error` 不因设备自报 `degraded=false` 被洗成健康） |
| 采集点 | 注册（`POST /api/v1/enroll/node`）、HELLO（`handlers._handle_hello`）、心跳（`runtime_service.record_heartbeat`）；缺字段/非法上报**不覆盖**已知状态 |
| 出参 | `NodeOut` 新增 `docker_tls`（`NodeDockerTlsOut`：state/enabled/error/degraded/detail）、`degraded`、`error`；列表/详情/创建/注册四条路径统一经 `node_docker_tls_view()` 组装 |
| 契约 | `scripts/export_openapi.py` 重导出，仓库副本 + 项目级副本同 sha256 `ab686bca…` |
| 文档 | `docs/deployment/04_node_supervisor.md` §「Console 侧可观测」：字段语义、capabilities 口径、运维自检命令 |

## 2. 证伪（基线必红）

| 用例集 | 基线 `d13db76` | 修复后 `4fc8892` |
|---|---|---|
| `tests/test_v12_n1_node_docker_tls.py`（8 例） | **8 failed**（`docker_tls` 键不存在 / 契约无 `NodeDockerTlsOut`） | 8 passed |
| `tests/test_node_backend_telemetry.py`（10 例） | **collection error**：`ImportError: cannot import name 'node_capabilities'` | 10 passed |

原始日志：`raw/baseline_console.log`、`raw/baseline_node.log`、`raw/after_console.log`。

## 3. 变异测试（5 组全红，`raw/mutations/summary.json`）

| 变异 | 注入的缺陷 | 被杀用例数 |
|---|---|---|
| M1 `capabilities_hardcoded` | `capabilities` 退回硬编码（未配后端也报 `docker_api`） | 2 |
| M2 `nodes_endpoint_without_view` | `GET /api/v1/nodes` 不合并 `docker_tls` 视图（回到字段缺失） | 5 |
| M3 `degraded_blind_trust` | `degraded` 盲信设备自报，不做 `missing`/`error` 复算 | 1 |
| M4 `no_url_redaction` | `error`/`detail` 不脱敏（凭据可能出容器） | 1 |
| M5 `not_persisted` | 采集后不落库（出参恒为 `null`） | 5 |

## 4. 回归矩阵（PostgreSQL 唯一发布基线）

`scripts/test_matrix.sh postgres`（`FA_TEST_PG_URL` 指向测试服务器 192.168.112.55）：

```
分支 v1.1.2/fix-n1（4fc8892）：1 failed, 1960 passed, 8 skipped in 1095.45s
基线 main@d13db76        ：1 failed, 1942 passed, 8 skipped in 1113.89s
```

两边的唯一红是同一条 `tests/test_v12_w11_http_tool.py::test_acceptance_8_no_secret_leaks_into_result_or_logs`
（`assert "sha256:" in logged` 拿到空日志 —— 全量套件里 `caplog` 抓不到 runtime logger 的
既有顺序干扰，与本卡改动无关；基线同样红）。分支多出的 18 passed = 本卡两套新用例
（10 + 8）。原始日志：`raw/postgres_matrix.log`、`raw/baseline_matrix.log`。

说明：矩阵在**分支工作树的隔离导出**上跑（仓库 + 项目级两份契约副本都指向本分支），
因为并行卡 `t_a074762d`（W2-1 迁移）正占用共享主检出，主检出里的
`docs/contracts/openapi.json` 属于另一条分支 —— 在共享主检出上跑
`test_openapi_contract_sync` 会拿别卡契约比对本卡 app（工作树固有伪差）。
隔离目录里两份契约均 PASS：

```
raw/contract_sync.log
```

同批定向回归（契约/控制协议/Console API/SEC-005 审计/Node 三套件/迁移门禁）：

```
101 passed, 2 skipped, 1 warning（raw/related_subset.log）
83 passed, 3 skipped（迁移链/冻结链/PG 矩阵/PG 备份，raw/migration_tests.log）
```

## 5. 验收对照

| 验收项 | 结果 |
|---|---|
| `GET /api/v1/nodes` 出参含 `docker_tls`（含 `state`）、`degraded`、`error` | ✅ `test_enroll_persists_docker_tls_and_nodes_endpoint_exposes_it` |
| `docker_tls.state` 枚举 `ok/not_configured/missing/error` | ✅ `test_openapi_exposes_node_docker_tls_fields` |
| 心跳/注册携带 `/ready` 的 `docker_tls` 落库 | ✅ 注册/HELLO/心跳三条链路各有用例（`docker_tls_json` 可解析） |
| `capabilities` 不再硬编码（未配 Docker 后端不报 `docker_api`） | ✅ `test_capabilities_drop_docker_api_without_backend` 等 |
| 真机 `node-a` 读到 `state="ok"`/`degraded=false`/`error=null` | ⏳ 需部署新镜像后在测试服务器复跑（本卡只到代码+单测层） |

## 6. 已知边界

- **迁移编号撞号**：本卡迁移 `0016_node_docker_tls` 与并行卡 `t_a074762d`（W2-1）
  的 `0016_operation_type_provision` 同为 `0015` 的子节点 —— 本分支单独是单 head，
  但两卡合入 main 时后到者必须重编号（`0017_*`，`down_revision` 指向先到者；
  同步 `scripts/sqlite_upgrade/manifest.json`、`ddl/` 与 4 处 head 断言）。
- **Node 状态不跟随 TLS**：心跳仍按设备自报 `status`（默认 `online`），
  `docker_tls.degraded` 是容器后端就绪度信号，不改 `status`（避免影响 UI/RBAC 过滤）。
- 真机验证依赖 v1.2 镜像部署（现役构建 `d13db76b` 不含本修复）。
