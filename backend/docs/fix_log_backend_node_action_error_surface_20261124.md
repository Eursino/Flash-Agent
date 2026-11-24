# 修复日志：node `/actions/*` 在 inspect 404 时返回 500 而非 `COMMAND_REJECTED`（容器错配的错误面）

- 日期：2026-11-24
- 任务卡：`t_5ba42913`（来源：`docs/code_review_report_compose_labels_r1.md` 事实链第 5 条）
- 结论：**已修复**。目标容器名/后端返回非 2xx 时，HTTP 旁路不再 500：`inspect` 404 →
  `400 COMMAND_REJECTED`，连接/TLS 等后端故障 → `503 BACKEND_UNAVAILABLE`；WSS 路径同一套语义
  （404 → 拒绝回执；连接故障 → `reconcile_required` + `BACKEND_UNAVAILABLE`）。
- 提交：`6e04a1a`（实现 + 用例）、本文件追加为 docs 提交（未 push，共享主仓只 add 本卡文件）。

## 1. 缺陷与根因

`t_a1acf44c` 已把「compose 起的容器名 == Node 目标容器名」钉死（正常路径不再触发），但错误面
本身与容器名修好与否无关：**只要 inspect 拿不到 2xx，HTTP 旁路就是 500。**

| # | 事实 | 证据位置 |
|---|---|---|
| 1 | `/actions/{action}` 先做归属校验，直接 `await inspect(supervisor.config.container)`，无 try/except | 修复前 `node/service.py:62` |
| 2 | `DockerApiBackend.inspect` = `GET {base}/containers/{name}/json` + `raise_for_status()`，容器不存在时 Docker 返回 404 | `node/backends.py:90-93` |
| 3 | `/actions/{action}` 只捕获 `CommandRejected`（400）与 `BackendUnavailable`（503），`httpx.HTTPStatusError` 未捕获 → FastAPI 默认 **500** | 修复前 `node/service.py:146-154` |
| 4 | WSS 路径 `node/control_client.py::_execute` 虽然**没有**漏成未捕获（有兜底 `except Exception`），但 404 被记成 `OPERATION_UNCERTAIN` → `reconcile_required`，把「部署方配错容器名」误报成「结果不确定、需对账」 | 修复前 `node/control_client.py:436-440` |

语义：这是「无法校验目标容器」= **fail-closed 的拒绝**，不是服务故障。500 会被 Console 当服务
异常、无法提示部署方「容器名/后端配错」，还污染告警与重试策略。

## 2. 错误面收敛（本次修复的核心）

`inspect + 归属 Label 校验 + 异常翻译` 收敛成**唯一入口**
`node/ownership.py::ensure_container_owned()`，HTTP 旁路（`node/service.py::_verify_action_ownership`）
与 WSS（`node/control_client.py::_execute`）都调它，避免两条入口再次漂移：

| 后端结果 | 抛出异常 | HTTP 旁路 | WSS 回执 |
|---|---|---|---|
| 后端没有 `inspect` | `CommandRejected` | 400 `COMMAND_REJECTED` | `COMMAND_REJECTED` 拒绝 |
| `inspect` **404**（容器不存在 = 容器名/后端配错） | `CommandRejected` | **400 `COMMAND_REJECTED`** | `COMMAND_REJECTED` 拒绝（原为 `OPERATION_UNCERTAIN`） |
| `inspect` 其它非 2xx（4xx/5xx） | `BackendUnavailable` | 503 `BACKEND_UNAVAILABLE` | `reconcile_required` |
| 连接/TLS/超时（`httpx.RequestError`，含 `ConnectError`） | `BackendUnavailable` | 503 `BACKEND_UNAVAILABLE` | `reconcile_required` |
| 后端抛其它异常（兜底） | `BackendUnavailable` | 503（不再 500） | `reconcile_required` |
| Label 缺失/不符 | `CommandRejected` | 400 `COMMAND_REJECTED` | `COMMAND_REJECTED` 拒绝 |

不变量（未被放松）：401 口令校验顺序不变；无法校验归属一律不执行容器动作（fail-closed）；
`CommandRejected` 仍是 `ValueError` 子类，旧调用方语义不变；未新增第三方依赖（`httpx` 原已是依赖）。

404 的 message 带可操作提示：

```
目标容器不存在（flash-agent-runtime-TYPO），无法校验归属，拒绝执行；请核对 FA_NODE_RUNTIME_CONTAINER 与容器实际名称
```

## 3. 改动文件

| 文件 | 改动 |
|---|---|
| `node/ownership.py` | 新增 `ensure_container_owned()`：inspect → 归属 Label 校验 → httpx 异常翻译（含 `Exception` 兜底），模块 docstring 说明它是两入口唯一入口 |
| `node/service.py` | `_verify_action_ownership` 改调 `ensure_container_owned`（删除本地 inspect/校验/翻译逻辑） |
| `node/control_client.py` | `_execute` 的归属校验改调 `ensure_container_owned`（404 走拒绝回执而非兜底分支） |
| `tests/test_node_supervisor.py` | +4 用例（HTTP 404→400、ConnectError→503、真实 `DockerApiBackend`+`MockTransport` 两种映射） |
| `tests/test_node_security.py` | +2 用例（WSS 404→拒绝、WSS 连接故障→`reconcile_required`） |

无 API 契约/OpenAPI 变化（状态码集合本来就是 400/503，本次只是让 404 与后端故障落到这两个分支），
无数据库/配置项变化。

## 4. 用例（6 条，全部为新增）

`tests/test_node_supervisor.py`：

1. `test_node_action_inspect_404_is_command_rejected_not_500` — `TestClient(raise_server_exceptions=False)`
   确保 500 会以响应形式出现；断言 `!= 500`、`== 400`、`error.code == COMMAND_REJECTED`、
   含「目标容器不存在」与 `FA_NODE_RUNTIME_CONTAINER`，且 `backend.calls == []`（没有执行动作）。
2. `test_node_action_inspect_connect_error_is_backend_unavailable` — `httpx.ConnectError` → 503 + `BACKEND_UNAVAILABLE`。
3. `test_docker_backend_inspect_404_maps_to_command_rejected` — 真实 `DockerApiBackend` + `httpx.MockTransport`
   返回 404 → `raise_for_status()` 真实抛错 → `ensure_container_owned` 映射为 `CommandRejected`
   （证明打的是真实代码路径，不是测试替身）。
4. `test_docker_backend_inspect_transport_failure_maps_to_backend_unavailable` — 同上，连接失败 → `BackendUnavailable`。

`tests/test_node_security.py`：

5. `test_wss_inspect_404_is_rejected_not_uncertain` — WSS 404 → `phase=rejected`、`status=failed`、
   message 含 `COMMAND_REJECTED` + 「目标容器不存在」、`rejections[-1]["code"] == "COMMAND_REJECTED"`，
   且未调用 stop/start。
6. `test_wss_inspect_transport_failure_is_backend_unavailable` — WSS 连接故障 → `reconcile_required` +
   message 含 `BACKEND_UNAVAILABLE`。

### 变异验证（证明用例真的钉住了缺陷）

在隔离 worktree @`6e04a1a` 内把 `ensure_container_owned` 的 httpx 翻译删掉（还原修复前行为）：

```
6 failed, 24 passed in 4.38s
FAILED tests/test_node_supervisor.py::test_node_action_inspect_404_is_command_rejected_not_500
FAILED tests/test_node_supervisor.py::test_node_action_inspect_connect_error_is_backend_unavailable
FAILED tests/test_node_supervisor.py::test_docker_backend_inspect_404_maps_to_command_rejected
FAILED tests/test_node_supervisor.py::test_docker_backend_inspect_transport_failure_maps_to_backend_unavailable
FAILED tests/test_node_security.py::test_wss_inspect_404_is_rejected_not_uncertain
FAILED tests/test_node_security.py::test_wss_inspect_transport_failure_is_backend_unavailable
```

即：6 条新用例逐个变红，24 条存量用例仍绿 → 新用例确实覆盖本次缺陷，且未靠存量用例“陪跑”。
变异文件已 `git checkout --` 还原（worktree `git status` 干净）。

## 5. 端到端 curl 自测（真实 uvicorn + 真实 `DockerApiBackend`）

本机没有 Docker over TLS，故用**本地 HTTPS 假 Docker Engine API**（自签证书 + `SSL_CERT_FILE`
供 httpx 信任；该探针让 `GET /containers/<name>/json` 一律 404，等价于「容器名配错」）+ 真实
`node.service:app`，把整条链路（`DockerApiBackend.inspect` → `raise_for_status()` → FastAPI）跑起来。
故意把 `FA_NODE_RUNTIME_CONTAINER` 写成 `flash-agent-runtime-TYPO`：

```bash
# 1) 起 Node（故意写错容器名）
FA_NODE_ACTION_TOKEN=dev-token \
FA_NODE_ID=node-dev-1 \
FA_NODE_RUNTIME_CONTAINER=flash-agent-runtime-TYPO \
FA_NODE_DOCKER_API=tcp://127.0.0.1:9236 \
FA_NODE_VERIFY_LABELS=1 \
.venv/bin/python -m uvicorn node.service:app --host 127.0.0.1 --port 8091

# 2) 触发旁路动作 —— 期望 400 + COMMAND_REJECTED（不是 500）
curl -sS -o /tmp/node_action.json -w 'HTTP %{http_code}\n' \
  -X POST http://127.0.0.1:8091/actions/restart -H "X-Node-Token: dev-token"
cat /tmp/node_action.json
```

实跑结果（同一假 Engine API、同一 curl，两个版本并排对照）：

| 场景 | 修复前 @HEAD `cea4d88`（端口 8092） | 修复后 @`6e04a1a`（端口 8091） |
|---|---|---|
| 容器名配错（inspect 404） | `HTTP 500` `Internal Server Error` | `HTTP 400` `{"error":{"code":"COMMAND_REJECTED","message":"目标容器不存在（flash-agent-runtime-TYPO），无法校验归属，拒绝执行；请核对 FA_NODE_RUNTIME_CONTAINER 与容器实际名称"}}` |
| 后端不可达（Docker API 端口关闭） | `HTTP 500` `Internal Server Error` | `HTTP 503` `{"error":{"code":"BACKEND_UNAVAILABLE","message":"容器后端不可达（ConnectError），无法校验归属: All connection attempts failed"}}` |
| 正常面（容器名正确 + Label 一致） | —（未改路径） | `HTTP 200`，`restart` 全阶段 `draining→stopping→starting→health_checking→online` 且 `ok=true` |

第 3 行是回归面确认：收敛错误面没有把正常路径改坏（`/actions/restart` 仍 200 且阶段完整）。

## 6. 全量 pytest（基线以当时树为准）

```bash
# 隔离 worktree（只含本卡提交，不含其他 worker 的在途改动）
git worktree add -f <scratch>/wt-fix 6e04a1a
cd <scratch>/wt-fix
<main-repo>/.venv/bin/python -m pytest -o addopts="" -q --junitxml=<scratch>/junit.xml
```

### 6.1 本卡提交 `6e04a1a`（基线树）

- 结果：**735 passed / 2 skipped / 0 failed**（exit 0，270.05s）
- junitxml（权威计数）：`tests=737 failures=0 errors=0 skipped=2`
- 基线：本卡前 HEAD `cea4d88` 为 729 passed / 2 skipped；本次 **+6 用例 → 735 passed**，skip 不变

### 6.2 本卡 docs 提交 `06f2597`（= 本卡两提交 + 并行落地的兄弟提交 `3e35170`、`9090e88`）

- 结果：**766 passed / 2 failed / 2 skipped**（382.46s）
- 两条失败**均在兄弟提交的改动域**，与本卡无关（本卡 diff 只碰 `node/` 与两个 node 用例文件）：

| 失败用例 | 失败断言 | 归属 |
|---|---|---|
| `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry` | `store.session_messages(...) == []` 实际已记录用户/失败提示消息 | 兄弟提交 `9090e88`（AUD-007 会话日志入账） |
| `tests/test_wecom_channel.py::test_approval_payload_exposes_control_plane_fields` | 审批 payload 字段变化 | 兄弟提交 `9090e88`（AUD-006/007，runtime/console 域） |

证据：这两条单独放到 `6e04a1a`（仅含本卡提交）→ **2 passed**；放到 `9090e88`（仅兄弟提交，不含本卡 docs）
→ **2 failed**；放到 `06f2597` → 2 failed。即失败由兄弟提交引入，本卡未触碰其代码或断言。

- 两条 skip 均为既有的环境性跳过，非本卡引入：
  - `tests/test_fs_guard.py::test_f_type_read_is_unsigned`（64 位平台无法复现符号位问题）
  - `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[.../docs/contracts/openapi.json]`
    （该副本路径来自别的 worker 的 scratch 环境变量，与 node 代码无关）

## 7. 边界与后续

- 本次不改容器名、不改 compose（`t_a1acf44c` 已修）；本机无 compose CLI，未运行任何 compose 命令。
- 本卡未覆盖：Console 侧对 400/503 的提示文案（属前端/Console 工作）；如需「容器名配错 →
  部署指引」的 UI 文案，另开卡。
- 复现脚本（本地假 Docker Engine API、证书）只是临时探针，放在 scratch，未入库：
  若后续要把「curl 自测」做成可重复脚本，建议单独开卡加到 `scripts/`。
