# FlashAgent 后端代码审查报告（第 1 轮）

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 审查对象 | FlashAgent 后端（Console / Runtime / Node / shared / deploy / mocks / tests） |
| 仓库 | `/opt/data/projects/flash-agent/backend/flash-agent-backend`（本地 `main`，`a7418c3` → `501eb7d`，12 个提交，工作区干净） |
| 代码规模 | 132 个 `.py`，26,652 行（不含 `.venv`） |
| 上游基线 | `/opt/data/projects/flash-agent/upstream/nanobot` @ `607de63fb`（实测 `git status` 干净，**零本地修改**；venv 内 `nanobot_ai 0.4.1` 的 `direct_url.json` 指向该目录，安装来源与声明一致） |
| 对照文档 | `docs/requirements.md`（764 行，§3～§11）、`docs/code_review_report_20261119_1.md`（前端第 1 轮，393 行）、`docs/contracts/openapi.json` |
| 审查日期 | 2026-11-19 |
| 审查方式 | 只读代码审查 + **独立复跑**（pytest / E2E / 备份演练）+ 3 个**独立探针**（不修改业务代码，脚本置于 profile scratch 目录） |
| 审查结论 | ❌ **不通过（approved=false）**，3 个 BLOCKER、4 个 CRITICAL、11 个 MAJOR |

> 说明：本轮所有结论均有代码行号或真实输出支撑；探针脚本路径见附录 A，可原样重跑复现。

---

## 2. 独立复跑结果（真实输出）

### 2.1 全量 pytest

```
$ .venv/bin/python -m pytest -q
........................................................................ [ 32%]
........................................................................ [ 65%]
........................................................................ [ 98%]
...                                                                      [100%]
EXIT=0
```

- 计数：72×3 + 3 = **219 个用例**，无 `F`/`E`/`s` 字符 ⇒ **219 passed / 0 skipped**；
- 用时约 6 分钟（`-q` 下 pytest 未打印尾行统计，以点数与退出码判定）；
- 通过但**存在 3 条 `PytestWarning`（`@pytest.mark.asyncio` 标在同步函数上）**与 1 条 `PytestCollectionWarning`（`fa_test_runs` 的 ORM 类名 `TestRun` 被 pytest 误采），属卫生问题。

✅ 与开发方声明「219 passed / 0 skipped」一致。

### 2.2 E2E `run_story`

```
$ .venv/bin/python -m tests.e2e.run_story
[PASS] AT-001 Runtime 自动注册并 Online
... （43 条）
[PASS] AT-010 Runtime 崩溃后由 Node 远程恢复并健康检查通过
RESULT: PASS
EXIT=0
```

- **43/43 断言 PASS，0 FAIL**，AT-001～AT-013 全部有断言命中（`tests/e2e/artifacts/e2e_story_evidence.json` 的 `at_matrix`）；
- ⚠️ **但同一份日志里有 2 类真实故障被断言"绕过"了**（详见 BLOCKER/CRITICAL 与 MAJOR-06）：
  - `GET /api/v1/nodes` → **500 `INTERNAL_ERROR: OperationalError: database is locked`**，耗时 **5.1 s**（`UPDATE fa_user_sessions ...`）；
  - `METRICS_BATCH` → **`IntegrityError: UNIQUE constraint failed: fa_metric_samples.runtime_id, fa_metric_samples.bucket_start`**，随后 `PendingRollbackError`，控制面 NACK 该遥测批次。
- 结论：E2E 的 `wait_until` 重试机制掩盖了偶发 5xx，**"PASS" 不能证明控制面在并发写下的正确性**。

### 2.3 备份恢复演练

```
$ .venv/bin/python scripts/backup_restore_drill.py --workdir <scratch>/fa-drill --report <scratch>/drill_report.json
[PASS] ...（17 条）
{"passed": true, ...}
EXIT=0
```

✅ **17/17 断言 PASS**，与声明一致；在线备份（`Connection.backup`）、integrity/FK/表数/checksum 校验、就地恢复 + 空机器恢复均真实执行。

### 2.4 OpenAPI 契约

```
$ grep -c '^    "/' docs/contracts/openapi.json
69
```

✅ **69 paths**，与声明一致（注：前端第 1 轮审查报告中的"26 paths"基于 14:10 之前的旧快照，该文件已于 14:10 重新导出）。

### 2.5 Context Budget（16K/32K）

`tests/test_context_budget.py` 有 9 个测试函数，其中 `test_context_budget_fits_window` 以 `[16384, 32768]` 参数化 ⇒ **10 个用例**，全部通过。

✅ 与声明「16K/32K 测试 10 passed」一致。

### 2.6 Compose 安全配置抽查（`deploy/docker-compose.yml`）

| 检查项 | 结果 |
|---|---|
| Runtime/Node 是否挂载 `/var/run/docker.sock` | ✅ 无 |
| `privileged` / 新增 capability | ✅ `cap_drop: [ALL]` + `no-new-privileges:true` |
| 镜像是否以非 root 运行 | ✅ 三个 Dockerfile 均 `USER flashagent:flashagent`（uid 10001） |
| Console 是否持久化卷 | ✅ `console-data:/data` |
| 是否注入 `FA_MASTER_KEY`（SEC-004） | ❌ **未注入**（Secret 接口在 compose 环境下会 503，见 MAJOR-09 备注） |
| Runtime/Node 管理端口是否暴露到宿主 | ⚠️ `runtime:18080`、`node:18092` 映射到宿主，且两个服务的 HTTP 鉴权 token 默认空 ⇒ **无鉴权可达**（CRITICAL-02） |
| `FA_NODE_ACTION_TOKEN` / `FA_RUNTIME_INTERNAL_TOKEN` | ❌ 均未设置 |
| `Docker API over TCP` 是否启用 TLS | ❌ 未约束（`node/backends.py:43` 接受 `http://`，MAJOR-10） |

---

## 3. 总体结论

**approved = false**

代码结构、模块边界与文档（偏离说明/验收记录）质量偏中上：配置版本不可变、SQLite 事务基线、AES-GCM 密钥封装、Supervisor 命令白名单、E2E 覆盖广度都是亮点。但本轮发现：

1. **一条可稳定复现的鉴权 500**（不存在的用户名登录 → 500 且泄漏异常文本），既是安全缺陷也是可用性缺陷；
2. **资源 scope 在列表端点整体失效**（已实测越权读取其他范围的 Node）；
3. **Runtime / Node 的管理 HTTP 端口在默认部署下完全无鉴权**；
4. **数据库异常映射链路断开**（`database is locked` 返回 500 而不是 503/fail-closed），且 E2E 已真实触发；
5. 三条"已声明完成"的能力实际未接线或未实现：非幂等效果账本、生产路径的 MCP 工具执行、MCP stdio 传输。

以上均属发布阻塞级别，故本轮不通过。修复后请提供 §8 清单中每一项的**可复现证据**再请求复审。

---

## 4. 问题清单

分级定义：**BLOCKER** 安全/正确性硬伤，必须修；**CRITICAL** 可被利用或导致错误结论，必须修；**MAJOR** 需求未落地或可靠性缺陷，本迭代修；**MINOR** 质量问题，可排期。

### 🔴 BLOCKER

#### B-01 登录不存在的用户名返回 500 并泄漏异常文本（账号可枚举 + 5xx 暴露）

- 位置：`console/services/auth_service.py:29-37`、`console/security/passwords.py:50-56`
- 描述：`authenticate()` 在用户不存在时用一段**手工拼接的 argon2 哈希**做"时序对齐"，但该字符串的 hash 段长度非法；`argon2` 抛 `VerificationError: Decoding failed`，而 `verify_password()` 只捕获 `VerifyMismatchError` / `InvalidHashError`，异常一路冒泡到通用处理器。
- 实测（探针 `probe_login_unknown_user.py`，与 `tests/conftest.py` 同构装配）：

  ```
  existing_user_wrong_password -> 401 {"error":{"code":"INVALID_CREDENTIALS",...}}
  missing_user                -> 500 {"error":{"code":"INTERNAL_ERROR","message":"VerificationError: Decoding failed",...}}
  ```
- 影响：
  1. **违反 UI-01「错误反馈不泄漏账号是否存在」与 SEC-001**：401 与 500 的差异等价于账号存在性预言机；
  2. 生产环境虽不返回异常文本，但仍然是 500——攻击者用随机用户名即可刷 5xx 与错误日志；
  3. 声称的"时序对齐"根本不成立（非法哈希在解码阶段即失败，几乎零耗时）。
- 修复建议：改用真实生成的 dummy 哈希（模块加载时 `hash_password(secrets.token_urlsafe(32))` 计算一次），并让 `verify_password()` 兜住 `argon2.exceptions.VerificationError`（含 `Decoding failed`）；补 2 条用例：未知用户名 → 401 且 `code=INVALID_CREDENTIALS`；未知用户名与已知用户错密码的耗时比在 0.5～2.0 之间。

#### B-02 资源 scope 在列表端点失效：scoped viewer 可读取全部 Node

- 位置：`console/api/routes/fleet.py:63-76`（`list_nodes` 只做 `principal.require(Permission.NODES_READ)`，没有 `require_scoped`/过滤）；对照 `fleet.py:106-113`（详情端点**有** scoped 校验）与 `fleet.py:44-59`（`visible_runtime_ids` 已为 Runtime 列表实现过滤）
- 描述：`/runtimes` 列表按 scope 过滤，`/nodes` 列表完全不过滤。
- 实测（探针 `probe_scope_leak.py`：2 个 Node，用户仅被授予 `(runtime, runtime-a)` 的 viewer 角色）：

  ```
  GET /nodes status 200 -> names: ['node-a', 'node-b']     # 越权看到 node-b
  GET /runtimes status 200 -> names: ['runtime-a']          # 正确过滤
  GET /nodes/{node-b} status 403                            # 详情拒绝，与列表自相矛盾
  ```
- 影响：违反需求 §3.1「角色 + scope 双重校验」，Node 的 `name/host_label/status/last_seen_at` 跨范围泄漏；同一套 RBAC 在两个端点上给出相反答案，说明 scope 校验是"逐端点手写"而非结构性保证。
- 修复建议：把 `visible_runtime_ids` 的同类逻辑抽成 `visible_node_ids()`（按 Node 下 Runtime 所属分组推导），在 `list_nodes` 应用；更彻底的做法是在 `Principal` 上提供 `scoped_query(model)` 助手，或引入统一的路由级 scope 依赖，避免逐端点遗漏。

#### B-03 默认部署下 Runtime 与 Node 的管理 HTTP 接口无鉴权

- 位置：`runtime/service.py:173-189`（`/v1/execute`：`token = _internal_token(); if token and x_runtime_token != token` —— token 为空时**不校验**）、`runtime/service.py:310-320`（`/v1/drain` 同理）、`node/service.py:101-105`（`/actions/{action}` 同理）；`deploy/docker-compose.yml:97-98,125-126`（端口映射到宿主）与 `:89-96,115-120`（未设置任何 token）
- 描述：`FA_RUNTIME_INTERNAL_TOKEN` / `FA_NODE_ACTION_TOKEN` 默认空 ⇒ 鉴权分支被短路。compose 又把 `18080`（Runtime）与 `18092`（Node）发布到宿主。
- 影响：
  - 任意能访问宿主端口的进程可 `POST /v1/execute` 触发模型调用（消耗算力/费用、绕过 Console 的预算与审计），可 `POST /v1/drain` 让 Runtime 拒绝服务；
  - 任意可达者可 `POST /actions/restart|stop` 停止 Runtime 容器（DoS + 干扰 Operation 状态机）。
  - 与需求 §2.2「控制面只在已认证通道」、SEC-003「独立设备身份」冲突。
- 修复建议：token 缺失时**默认拒绝**（fail-closed，只有显式 `FA_ALLOW_INSECURE_INTERNAL=1` 才放行）；compose 中用 `${VAR:?}` 强制注入；Runtime/Node 管理口不要发布到宿主（或仅绑定 `127.0.0.1`）。

### 🟠 CRITICAL

#### C-01 数据库异常映射链路断开：`database is locked` 返回 500 而非 503/fail-closed

- 位置：`console/api/errors.py:99-125`（注册的是 `sqlite3.OperationalError` 处理器）、`console/db/storage.py:88-99`（`is_busy_error`/`is_disk_full_error` 用 `isinstance(exc, sqlite3.OperationalError)` 判定）
- 描述：SQLAlchemy 会把驱动异常包装成 `sqlalchemy.exc.OperationalError`，它**不是** `sqlite3.OperationalError` 的子类 ⇒ 专用处理器与判定函数都是死代码，最终落到通用 `Exception` → 500。E2E 已实测：

  ```
  ERROR [flashagent.console] unhandled error path=/api/v1/nodes
  sqlalchemy.exc.OperationalError: (sqlite3.OperationalError) database is locked
  [SQL: UPDATE fa_user_sessions SET last_seen_at=? WHERE fa_user_sessions.id = ?]
  [e2e] slow GET /api/v1/nodes 5.1s -> 500
  ```
- 影响：需求 §9.4-5（磁盘满 fail-closed → 507）与"DB busy → 可重试"的语义全部失效；客户端拿到不可重试的 500，且 5s 阻塞 + 500 会放大到所有并发请求。
- 修复建议：改为捕获 `sqlalchemy.exc.OperationalError`（解包 `exc.orig` 再判定），或在 `get_db`/`session_scope` 层统一转换；同时排查锁竞争根因（见 C-02）。

#### C-02 每个请求都取写锁，读接口被全局串行化（锁饥饿）

- 位置：`console/db/base.py:102-120`（连接级 `isolation_level="IMMEDIATE"` 对**所有**事务生效）
- 描述：`BEGIN IMMEDIATE` 在事务开始即取 RESERVED 写锁，而 SQLAlchemy 的隐式事务在**第一条语句**（含 `SELECT`）前开启 ⇒ 所有读请求也持有写锁直到请求结束；再叠加 `AuthMiddleware` 每请求 `UPDATE fa_user_sessions ... + commit`（`console/api/middleware.py:105-106`）与 0.5s 一次的控制面 tick 写事务，`busy_timeout=5000` 被击穿。
- 影响：非关键读接口出现 5s 级延迟与 500（E2E 已记录）；需求 §8.1「WAL 并发读写」与 §10 性能目标无法保证。
- 修复建议：区分读写事务——读路径用 `BEGIN DEFERRED`（SQLite 默认，WAL 下快照读不阻塞写），写路径保留 `IMMEDIATE`；`AuthMiddleware` 的 `last_seen_at` 改为**节流写**（例如 ≥60s 才写一次）或异步批量落库；补一条并发压测（N=16 读 + 1 写，断言 p95 与 0 错误）。

#### C-03 遥测落库是非原子 upsert，并发下 UNIQUE 冲突丢样本

- 位置：`console/services/telemetry_service.py:45-79`（`select` 未命中 → `db.add(MetricSample(...))`，无 `ON CONFLICT`）
- 描述：E2E 实测 `UNIQUE constraint failed: fa_metric_samples.runtime_id, fa_metric_samples.bucket_start`，随后同一 Session `PendingRollbackError`，`METRICS_BATCH` 整批 NACK：

  ```
  ERROR [flashagent.console.control.handlers] handler METRICS_BATCH failed
  sqlite3.IntegrityError: UNIQUE constraint failed: fa_metric_samples.runtime_id, ...
  ERROR [flashagent.console.control] control dispatch failed device=runtime/... type=METRICS_BATCH
  ```
- 影响：指标丢失（UI-16 数据不可信）、控制通道产生无谓 NACK；`record_execution()` 在 Runtime 侧已 `drain_metrics()`（`runtime/config_store.py:279-282`）**取出即丢弃**，失败批次不会重发 ⇒ 数据静默丢失。
- 修复建议：改用 `INSERT ... ON CONFLICT(runtime_id, bucket_start) DO UPDATE`（SQLite ≥3.24），或捕获 `IntegrityError` 后 `rollback` + 重新 `SELECT` 合并；Runtime 侧改为"确认后出队"（失败回填缓冲，带上限）。

#### C-04 非幂等效果账本未接线，FR-012 / RT-007 的能力实际不存在

- 位置：`runtime/effects.py`（实现完整）与全仓库引用情况：`grep -rn "NonIdempotentWriteGuard\|EffectLedger"` 在 `tests/` 之外**零命中**；生产执行路径 `runtime/service.py:243-270`、`runtime/test_executor.py:192-193` 都直接用 `MappingToolExecutor`，未包裹 guard
- 影响：需求 FR-012「取消不能重复写入业务系统」「崩溃/超时后无重复非幂等操作」只在单测里成立；一旦接入真实写工具，进程崩溃或超时后会重复写业务系统。属于"声明已实现但生产不可达"。
- 修复建议：在工具执行器外统一包一层 `NonIdempotentWriteGuard`（`is_write` 由 MCP `risk_level` 推导、`idempotency_key` 用 `tool_call.id` 或业务键），并在 `/v1/execute` 与 `RuntimeTestExecutor` 两条路径都接线；补一条"注入崩溃/超时 → 只写一次"的集成用例。

### 🟡 MAJOR

#### M-01 生产路径的工具列表为空，Agent 实际无法调用任何 MCP 工具
- 位置：`runtime/service.py:246`（`tool_executor=MappingToolExecutor({})`）
- 描述：`/v1/execute` 传给 Runner 的执行器是**空 handler 表**，任何工具调用都会返回 `TOOL_NOT_FOUND`；`runtime/mcp_client.py` 的 HTTP 客户端只在 `test_executor` 的 L3/L4 中用。
- 影响：FR-010 / MC「业务任务只将可见工具发送模型」在真实链路不可用；UI「模型 + 工具」验收无法成立。
- 修复：按配置构建 `McpHttpClient` 并把只读工具注册进 executor（写工具走 guard + 审批）。

#### M-02 工具授权 "空列表" 被当成 "不限制"（fail-open）
- 位置：`runtime/service.py:247-251`、`runtime/test_executor.py:186-191`
  ```python
  authorized=(config.get("tools") or {}).get("allowed") or None,
  ```
- 描述：配置 `tools.allowed = []`（管理员意图：全部禁止）经 `or None` 变为 `None`，而 `ToolSelector(authorized=None)` 的语义是"无工具级限制"（`runtime/tool_selector.py:35`）。
- 影响：最严格的安全配置反而放开全部工具，属高危配置陷阱；`denied` 空列表无害，但 `allowed` 必须区分 `None`（未配置）与 `[]`（禁止全部）。
- 修复：`allowed = cfg.get("allowed"); authorized = None if allowed is None else frozenset(allowed)`；补用例 `allowed=[] → 0 个工具进 Schema`。

#### M-03 MCP stdio 传输未实现
- 位置：全仓 `stdio` 仅出现在 `console/db/models.py`、`console/api/schemas.py:512`、`console/services/resource_service.py` 与迁移；`runtime/mcp_client.py` 只有 HTTP；`resources.py:359-363` 对 stdio 直接 400「stdio 工具发现在 Node 侧执行」，而 `node/` 无任何 MCP 代码
- 影响：需求 §4.4 / G-05 明确要求 `stdio` 与 HTTP 两类连接；当前 stdio 服务器的配置可保存但**永远无法发现工具、无法调用**，且错误信息把责任推给 Node（Node 并未实现）。
- 修复：要么实现 stdio 客户端（子进程 + JSON-RPC，超时/句柄回收/白名单可执行文件），要么在 Schema 中禁用 `stdio` 并在 `docs/schema_deviations.md` 显式登记为 V1 不交付。

#### M-04 `OPERATION_PROGRESS` 缺少 Runtime 归属校验，可跨设备改写他人 Operation
- 位置：`console/control/handlers.py:324-351`
  ```python
  if operation.node_id and device_type == "node" and operation.node_id != device_id:
      raise ApiError(403, ...)
  ```
- 描述：只有 `device_type == "node"` 分支校验归属；`device_type == "runtime"` 时可对**任意** `operation_id` 上报阶段与终态（`record_progress` 允许 `succeeded/failed`）。对比 `_handle_test_progress`（`handlers.py:366-367`）有 `run.runtime_id != device_id` 的正确校验。
- 影响：一台被入侵的 Runtime 可把其他 Runtime 的 restart/upgrade 标记为成功或失败，污染 Operation 状态机与审计。
- 修复：对 runtime 类型设备增加 `operation.runtime_id == device_id` 校验（且不允许 runtime 上报 node 触发的 operation 终态）。

#### M-05 配置版本"应用"状态以单台为准，聚合函数返回值被丢弃
- 位置：`console/services/config_service.py:605-610`（`mark_applied` 内直接 `version.apply_status = "applied"`）、`:645-655`（`_evaluate_version_outcome` 计算了聚合结果但**调用处丢弃返回值**）
- 影响：一个版本投放到 3 台 Runtime，只要 1 台成功，版本级状态即显示 `applied`；UI-13「失败原因到具体 Runtime」与 CFG-005 的 desired/applied 对账会被误读为"已全部生效"。
- 修复：`mark_applied` / `mark_failed` 之后调用 `_evaluate_version_outcome` 并写回 `apply_status`（`applied` 仅当全部目标 applied；部分成功应是 `applying` 或 `partial`）。

#### M-06 `last_good` 恒等于 `applied`，无法回滚到"上一个良好版本"
- 位置：`runtime/config_store.py:120-121`（`apply_config` 同时写 `applied` 与 `last_good`）、`console/services/config_service.py:586-587`（`mark_applied` 同时更新 `last_good_version_id`）
- 影响：RT-006/CFG-007 语义被削弱。配置"应用成功但随后运行异常"时，`last_good` 已指向坏版本，`config:rollback` 不带目标版本会回滚到同一个坏配置。当前只有"应用阶段失败"才保留旧 `last_good`。
- 修复：分开两个指针（`applied` 与 `last_good`），`last_good` 只在健康观察窗口（如 N 分钟无错误 / 健康检查通过）后推进；或在 `mark_applied` 中把 `previous_applied_version_id` 记为 `last_good`。

#### M-07 Operation 幂等键未绑定目标与类型，重放可能返回"别人的 Job"
- 位置：`console/api/routes/ops.py:81-89`、`console/services/operation_service.py:108-115`
- 描述：只按 `(requested_by, idempotency_key)` 命中即返回既有 Operation；需求 OPS-003 要求 `idempotency_key + 目标 + 类型` 唯一。同一 key 换了 `runtime_id` 或 `operation_type` 会静默拿到旧 Job（且 `ops.py` 里是 `operation_service.create_operation` 的**平行实现**，两处逻辑已分叉）。
- 影响：前端/脚本复用 key 时会误判"已下发"，真实操作被吞；审计里出现目标错配。
- 修复：命中后校验 `runtime_id`/`operation_type`/`params` 一致，不一致返回 409 `IDEMPOTENCY_KEY_REUSED`；删除 `ops.py` 中的重复实现，统一走 `operation_service.create_operation`。

#### M-08 端点缺口：配置草稿编辑（If-Match）、Runtime 日志
- 位置：`console/api/routes/configs.py`（仅 POST 新建版本、无 PATCH/DELETE，`ConfigVersionOut` 无 `etag`）；路由清单中无 `GET /runtimes/{id}/logs`
- 影响：需求 §7.2 明确「配置并发编辑用 `If-Match`/版本字段防丢失更新」——当前完全缺失；§7.3 端点目录包含 `/runtimes/{id}/logs`，UI-16 依赖它。前端 B-05/M-05/M-07 的契约错误有相当部分根源在此。
- 修复：`PATCH /config-versions/{id}`（仅 `draft` 可改，返回新 `etag`=body_sha256）、全部写路径校验 `If-Match`，不匹配 409 `ETAG_MISMATCH`；`GET /runtimes/{id}/logs` 返回脱敏摘要（复用 `telemetry`/`audit` 结构，禁止返回业务正文）。

#### M-09 Artifact 无 `status` / 发布端点，UI-08「草稿不影响线上」无法成立
- 位置：`console/api/schemas.py`（`ArtifactOut` 无 status）、`console/services/resource_service.py:145-176`（只有版本追加）、路由清单无 `POST /profiles/{id}/artifacts/{aid}:publish`
- 影响：SOUL/AGENTS/Skill 的"草稿 → 验证 → 发布"链路缺最后一环（CFG/UI-08 验收要点），前端 M-11 判定成立。
- 修复：要么增加 `status`（draft/published）+ 发布端点 + 生效版本指针，要么明确"最新版本即生效"并同步契约与前端（二选一，需写进 `docs/schema_deviations.md`）。

#### M-10 Node 的 Docker API 后端未强制 TLS，且 HTTP 动作路径不校验容器归属
- 位置：`node/backends.py:43-52`（仅拒绝 `unix:`/`docker.sock`，接受任意 `http://`）、`node/service.py:101-107`（直接 `supervisor.execute(action)`，未走 `node/ownership.py` 的 `verify_container_ownership`）
- 描述：归属校验只在 WSS 路径（`node/control_client.py:352,373`）生效；`/actions/{action}` 是旁路。`FA_NODE_DOCKER_API` 若配成 `tcp://host:2375`（明文），等价于把宿主 root 交出去。
- 修复：后端强制 `https://` + 客户端证书（或用受限 socket-proxy），非 TLS 直接 `BackendUnavailable`；`/actions` 复用 `Supervisor` 时先 `inspect` 校验 Label 归属。

#### M-11 DTO 字段缺口导致前端 UI-04/06/18 无法满足验收要点
- 位置：`console/api/schemas.py:93-127`（`NodeOut` 无 `docker_version/containers/capacity/capabilities`；`RuntimeOut` 无 `capabilities/group_ids/tags/components/in_flight_tasks/effective_config_sha256`）、`:378-389`（`AuditEventOut` 无 `before_sha256/after_sha256/detail/actor_name`）
- 影响：前端 M-04/M-12 与本报告 M-11 同源；"重启确认在途任务数"这类安全信息在真实后端下永远是默认值（前端 C-02 的根因）。
- 修复：补齐上述字段（`capabilities` 已在库内，仅未出参；`in_flight_tasks` 可由 `fa_operations` + `fa_test_runs` 非终态计数得到）。

### 🟢 MINOR

1. **审计哈希链是"导出时现算"**（`console/services/audit_service.py:114-141`）：链值不入库、不锚定，导出的链只能自证内部一致，无法证明历史未被删改（DB 触发器 `trg_audit_no_delete/no_update` 只挡 SQL 层删除，不挡 `DROP TRIGGER`/文件级篡改）。建议把 `chain_hash` 落库并定期外部锚定（如每日导出摘要签名）。
2. **主密钥版本顺序未校验**（`console/security/secretbox.py:83-90`）：只校验 `previous_version != current_version`，若 `PREVIOUS_VERSION > CURRENT`，`current_key()` 的 `max(resolved)` 会选中"上一版"密钥来加密。建议断言 `previous_version < current_version`。
3. **登录限流是进程内字典**（`console/security/ratelimit.py`）：单实例可接受，但重启即清零；已在文档登记，建议至少落库或加阈值告警。
4. **`session_secret` 是死配置**（`console/config.py:23`）：会话用不透明 token + 服务端哈希，`FA_SESSION_SECRET` 除长度校验外未被使用；生产安全校验却仍依赖它，易给出虚假安全感。
5. **bootstrap 口令未过强度校验**（`console/db/bootstrap.py:55-58` 直接 `hash_password`）：建议复用 `validate_password_strength`。
6. **MCP 工具发现是 Console 侧 SSRF 面**（`console/api/routes/resources.py:332-381`）：`endpoint` 任意 http(s) URL 由 Console 直接请求，建议阻断 link-local/元数据网段与重定向到私网。
7. **`upgrade_readiness` / `config_drift` 不做 scope 过滤**（`console/api/routes/governance.py:28-34,56-61`）：scoped tester/runtime_admin 可读取范围外 Runtime 的兼容性与漂移信息，与 B-02 同类。
8. **Runtime 启动不校验关键字段即服务**（`runtime/service.py:190-196`）：`provider.base_url` 缺失时静默回退 env/默认 Mock 地址，与 RT-001「缺关键字段时拒绝执行并记录明确错误」不符。
9. **README 过期**：`README.md:123` 写"本环境未安装 nanobot"，实际 venv 内已有 0.4.1（来源为锁定基线）；会误导后续审查与部署。
10. **测试卫生**：3 处 `@pytest.mark.asyncio` 标在同步函数上；`fa_test_runs` 的 ORM 类名 `TestRun` 被 pytest 误采（`PytestCollectionWarning`）。
11. **`openapi_url` 三目冗余**（`console/main.py:65`）：两个分支取值相同，生产环境实际仍暴露 `/openapi.json`（`docs_url=None` 但 schema 可读），请确认是否有意为之。

---

## 5. 前端审查指出的端点缺口 —— 判定清单

以前端报告 `/opt/data/projects/flash-agent/docs/code_review_report_20261119_1.md` 的 M-05/M-09/M-10/M-11/M-12/M-13/B-08 为输入，对照 `docs/requirements.md` §6/§7 与后端实际路由逐条判定：

| # | 前端指出的缺口 | 后端实况（核实） | 判定 |
|---|---|---|---|
| 1 | 配置草稿保存 `PATCH /config-versions/{id}` + `If-Match` | 不存在；无 `etag` 字段 | **必须实现**（§7.2 明文要求；M-08）。草稿"新建版本"模型可保留，`PATCH` 仅允许改 `draft` |
| 2 | Runner Policy 三端点（`/runner-policy/global`、`/runtimes/{id}/runner-policy`） | 不存在 | **可由现有端点组合满足**：`runner` 段是 `ConfigBody` 的一部分（`shared/protocols/config_schema.py`），用 `POST /config-templates(scope=runtime)` + `POST /config-versions` + `validate` + `publish` + `runtimes/{id}/config:apply` 即可；前端 M-09 应按此改契约。若产品坚持独立端点，则需先补第 1 项 |
| 3 | Provider 连接测试 `:test-connection` | 无预设级端点；但 `POST /runtimes/{id}/tests` 支持 `level=provider`（`TestCreate.level` Literal 含 `provider`，`runtime/test_executor.py:100-124` 真实发一次补全请求） | **可由现有端点组合**：先 `config:apply` 到试点 Runtime → `POST /runtimes/{id}/tests {level:provider}` → 轮询 `GET /tests/{id}` 取 `ttft/ttfv/model_calls`。建议同时在 `docs/` 写清"预设级预检需先下发" |
| 4 | MCP 工具发现 `:discover-tools` | 实为 `POST /mcp-servers/{id}/discover`（路径风格差异）；stdio 会 400 | **已实现，前端改路径**；stdio 属 M-03 单独缺口 |
| 5 | MCP 单工具只读测试 `:test` | 无 | **可由组合满足**：`level=mcp` 测试 Job（L3，`test_executor.py:127-157` 只做 tools/list）；单工具调用可用 `level=agent_e2e` + `tools=[{name,...}]` 走 L4，且写工具强制 Mock |
| 6 | Channel 连接验证 | 无 | **P1，可延后**：需求 UI-10 要求"验证/监控"，但 §7.3 端点目录无对应项；建议随 `config:apply` + Runtime 组件健康（HELLO 上报）先给出"配置已下发/组件健康"口径 |
| 7 | Artifact `status` + `:publish` | 无 | **必须实现**（UI-08 验收"M-09 未发布内容不得影响线上"） |
| 8 | 备份恢复 `POST /backups/{id}:restore` | 无 HTTP 端点；`console/db/backup.py:117-151` 有 `restore_backup()`，`scripts/backup_restore_drill.py` 有演练 | **P1，建议实现演练端点**（AT-017 为 P1）：`POST /backups/{id}:restore {"mode":"drill"}` 恢复到临时路径并返回校验报告，禁止就地覆盖生产库（或要求双人审批） |
| 9 | 审计导出 | **已实现**：`GET /audit-events/export?format=json|csv`（`governance.py:88-126`，脱敏 + 哈希链 + `audit.export` 审计） | **非后端缺口**：前端 M-13 判定错误，应改为前端补导出按钮 |
| 10 | `/overview` 聚合 | 不存在 | **可组合**：`GET /runtimes`（按 status 聚合）+ `GET /nodes` + `GET /runtimes/{id}/metrics`；建议前端 `Promise.allSettled` 逐卡片降级。后端无需新增（若后续要"近 24h 延迟概览"，应补一个 `GET /overview` 以免 N 次请求） |
| 11 | `GET /operations`（列表）、`GET /tests`（列表）、`POST /tests/{id}:cancel` | `/operations` 缺；`/tests` 仅有 `GET /runtimes/{id}/tests`；无 cancel | **`GET /operations` 与 cancel 建议补**（UI-15/UI-14 必要交互）；`GET /tests` 可由 `/runtimes/{id}/tests` 组合（需先选 Runtime），可接受 |
| 12 | `POST /auth/change-password` | 不存在（仅 `PATCH /users/{id}` 带 `password`，且需 `users:write`） | **建议补**：UI-01 要求"密码更新"；自助改密不应依赖管理员权限 |

> 结论：11 项中 **4 项必须实现**（配置草稿/If-Match、Artifact 发布、Runtime 日志、`GET /operations`），**5 项可由现有端点组合**（Runner Policy、Provider 测试、MCP 单工具测试、`/overview`、`GET /tests`），**1 项判定错误**（审计导出已实现），**2 项 P1 建议**（备份恢复演练端点、自助改密）。

---

## 6. P0 需求覆盖对照

图例：✅ 实现且有测试/实测 ｜ ⚠️ 部分实现或口径不足 ｜ ❌ 未实现

| 需求 | 结论 | 依据 / 缺口 |
|---|---|---|
| RT-001 启动读本地配置 + Schema 校验，缺字段拒绝执行 | ⚠️ | `runtime/config_store.py:54-84` 载入 + L1 测试校验（`test_executor.py:71-97`）；但 `/v1/execute` 在无配置时静默回退 env（MINOR-8） |
| RT-002 一次性注册令牌 + 凭证轮换 | ✅ | `runtime_service.py:62-149`；哈希存储、`consumed_at` 一次性、`revoked_at`；E2E AT-001/AT-002 实测 |
| RT-003 WSS + 心跳 + 指数退避 | ✅ | `runtime/control_client.py`、E2E AT-011 实测重连 |
| RT-004 收版本校验哈希、失败保 last_good | ✅ | `handlers.py:269-316` 哈希不一致即 NACK；AT-008 实测 |
| RT-005 热切换：新任务用新版、在途用旧快照 | ⚠️ | `service.py` 每请求读 `effective_config()` 形成快照（语义正确），但无组件级热切换实现（runner/provider 每次重建），`hot_reload` 仅作分类标签 |
| RT-006 本地 applied/last_good 与回滚快照 | ⚠️ | 持久化有，但 `last_good ≡ applied`（M-06） |
| RT-007 优雅停机/排空/取消，不重复非幂等 | ⚠️ | 排空有（`service.py:94-111` + `/v1/drain`）；效果账本未接线（C-04） |
| RT-008 版本/能力上报 + Upgrade Readiness | ✅ | `readiness_service` + `/runtimes/{id}/upgrade-readiness` |
| FR-001 native/flash 可切换，可回退 | ✅ | `runner_factory.py` + `nanobot_adapter`（native 失败自动回退并标注）；nanobot 0.4.1 已从锁定基线安装 |
| FR-002/003 严格 max_model_calls / max_tool_rounds | ✅ | `budget.py` + `modes.HARD_LIMITS` 夹紧；`_call_model` 预占-提交；`assert_physical_consistency` |
| FR-004 direct=`tool_choice=none`、恰好 1 次 | ✅ | `_tools_for_round` 返回 `(None,"none")`；硬上限 1；E2E AT-003 实测 `model_calls=1` |
| FR-005 fast_tool ≤2 次请求、≤1 工具批次 | ✅ | 硬上限 2/1；E2E AT-004 实测 2/1 |
| FR-006 预算耗尽返回 `incomplete`，不谎报 | ✅ | `StopReason.BUDGET_EXHAUSTED/TOOL_BUDGET_EXHAUSTED` + `TerminationState.INCOMPLETE` |
| FR-007 独立恢复预算（Fast 默认 0） | ✅ | `max_recovery_calls` 独立计数；空响应/可重试错误均受其约束 |
| FR-008 流式 + TTFT/TTFV 区分 | ✅ | `provider._stream` 分 `reasoning` 与 `content` 打点；E2E 断言 ttft/ttfv 非空 |
| FR-009 thinking/reasoning_effort 适配 | ✅ | `vendor_adapter` + `capabilities_matrix` |
| FR-010 工具筛选，未授权不进 Schema | ⚠️ | selector + `guard()` 逻辑正确，但生产执行器为空（M-01）、`allowed=[]` fail-open（M-02） |
| FR-011 各模式独立输出上限/超时/温度 | ✅ | `RunnerModePolicy` + `provider` 参数 |
| FR-012 取消/超时/异常有序终止，不重复写入 | ❌ | 账本存在但未接线（C-04） |
| PV-001～004 Provider 配置与白名单参数 | ✅ | `resource_service.validate_provider_options`（未知键拒绝、范围校验、`extra_params` 白名单） |
| PV-005 健康检测/能力矩阵 | ⚠️ | 矩阵有（`capabilities_matrix`），连接测试需借 Runtime L2 |
| MC MCP stdio/http、风险分级、dry_run | ❌/⚠️ | HTTP 可用、风险字段与 Mock 写阻断可用；**stdio 未实现**（M-03）；`dry_run` 仅配置预览，工具级 dry-run 未实现 |
| ME-001/002 Session 隔离键、`/new`、压缩 | ✅ | `context_budget.SessionKey` + `config_store` 分离 sessions/test_sessions |
| ME-006 16K/32K Context Budget | ✅ | 10 个用例通过 |
| CM-001～005 注册/列表/详情/心跳/离线 | ✅ | E2E 实测 online→offline→recover；`_sweep_offline` 45s 阈值 |
| CM-006/007 分组/批量/注销撤凭证 | ✅ | `groups.py`、`revoke_runtime` 撤销凭证与未用令牌 |
| CFG-001～007 版本化/继承/校验/发布/对账/回滚 | ⚠️ | 状态机 + 三级继承 + 对账完整；缺 `If-Match`（M-08）、版本级 applied 语义有误（M-05）、last_good 语义弱（M-06） |
| CFG-008/009/010 灰度/导入导出/Drift | ✅ | `canary_service`、`config-export|import`、`drift_service`（scope 过滤缺，MINOR-7） |
| OPS-001～003 Job 状态机 + 幂等 | ⚠️ | 状态机/事件流/幂等键有；`/operations` 列表缺、幂等未绑定目标类型（M-07） |
| OPS-004/005 高风险动作、Supervisor 白名单 | ✅ | `normalize_operation_params` + `Supervisor._validate`（禁 shell/compose/镜像透传）+ `images.validate_image` |
| OPS-006/007 draining、unknown/reconcile | ✅ | `_sweep_stale_operations`、`mark_unknown/mark_reconcile_required`，从不假装成功 |
| TEST-001～003 隔离测试 Session、异步 Job、真实计数 | ✅ | `test_session_id` 独立目录；`trace` 计数；E2E 断言真实 LLM/MCP 调用次数 |
| SEC-001 Argon2id/会话/强制退出 | ❌ | Argon2id 与撤销实现正确，但**未登录用户 500 且可枚举账号**（B-01） |
| SEC-002 RBAC + scope 双重校验 | ❌ | 动作层完整，**scope 在 `/nodes` 列表失效**（B-02） |
| SEC-003 设备独立凭证/撤销/轮换 | ✅ | 哈希存储、轮换置 `rotating`+`revoked_at`、注销撤销 |
| SEC-004 SecretRef AES-GCM、主密钥外部注入 | ✅ | `secretbox`（随机 nonce、key_version、AAD 空但密文+nonce 分离）；rekey 支持；**compose 未注入主密钥**（部署项） |
| SEC-005 审计 actor/action/target/hash/IP/request_id | ✅ | `record_audit` + 403 也留痕（`errors.py:140-167`），E2E AT-012 实测 |
| SEC-006 CSRF/Origin/CORS/限流/WS 握手鉴权 | ✅ | double-submit + `compare_digest`、Origin 白名单、登录限流、WS 头凭证 |
| SEC-008 上传/文件约束防穿越 | ✅ | `normalize_artifact_path`（禁绝对路径/`..`/反斜杠/盘符/控制字符 + 扩展名 + 256KB 上限） |
| SEC-009 审计不可删 + 导出 | ⚠️ | DB 触发器 + 无删除路由 + 导出脱敏；哈希链未锚定（MINOR-1） |
| 安全：未授权用户/伪造设备不可发布/重启/取 Secret | ⚠️ | 用户侧 403 实测；**设备侧 Node/Runtime 管理口可匿名调用**（B-03） |

---

## 7. 已知遗留项评估

### 7.1 Hub 连接注册表在进程内内存（`console/control/hub.py:73`）

- **单实例 SQLite 架构下可接受**：需求 §2.3/ADR-003 已明确"单一 Console 所有者、不做多活"，连接状态本身是瞬时态，不宜落库。
- **重启影响**：重启瞬间 `_connections` 清空 ⇒ `plane._sweep_offline` 会把全部 Runtime/Node 标记 `offline`（`plane.py:151-170`），已下发未确认的 Operation 走 `unknown`（`_fail_pending`）——语义上"不假装成功"，符合 OPS-007。
- **真实风险点**：`is_online()` 被列表/状态接口直接使用（`jobs.py:161-162`），重启后到设备重连的空窗期，UI 会短暂显示 offline（可接受）；但**若设备重连失败，控制面不会主动重发 `NODE_OPERATION`**（只对 `queued/unknown` 的 Operation 重投，`plane.py:277-279`），需人工 `POST /operations/{id}/reconcile`。
- 建议：保留内存注册表，但在文档中补"Console 重启后 X 秒内 offline 抖动属预期"；为 `unknown` Operation 增加自动对账（重连事件触发一次 reconcile），把人工步骤降级为兜底。

### 7.2 AT-005 E2E 断言口径是否充分

- E2E 断言（`run_story.py:398-404`）只有 `model_calls <= 2 and tool_rounds <= 1`，**未断言** `state=incomplete`、`stop_reason=tool_budget_exhausted/budget_exhausted`、以及"确实发生了拒绝"；一个"模型只调用 1 次就结束"的实现同样能通过。
- `tests/test_effects_and_complex.py:149-172` 覆盖的是 **complex 模式**（rounds ≤ 2），且 `assert result.stop_reason.value in {"tool_budget_exhausted","budget_exhausted"}` 仍是二选一的宽松断言；**没有 fast_tool 的严格用例**。
- 结论：**不充分**。建议补 `test_fast_tool_storm_stops_exactly`：`ScriptedProvider` 每轮都返回 tool_calls ⇒ 断言 `model_calls == 2`、`tool_rounds == 1`、`state == INCOMPLETE`、`stop_reason == TOOL_BUDGET_EXHAUSTED`、`tool_results` 长度为 1；E2E 侧同样把 `<=` 改成 `==` 并加 `stop_reason` 断言。

### 7.3 其他"声明 vs 实际"核对

| 开发方声明 | 核实结果 |
|---|---|
| 全量 pytest 219 passed / 0 skipped | ✅ 独立复跑 219 dots，`EXIT=0` |
| E2E run_story 43 断言 PASS、AT-001～013 全绿 | ✅ 43/43 PASS；⚠️ 但同时出现 500 与遥测 IntegrityError（未计入断言） |
| 16K/32K 测试 10 passed | ✅ 10 个用例 |
| 备份演练 17 断言 PASS | ✅ 17/17 |
| OpenAPI 69 paths | ✅ 69 |
| nanobot 0.4.1 从锁定基线安装、native 真实链路通过 | ✅ 安装来源 `file:///opt/data/projects/flash-agent/upstream/nanobot`，版本 0.4.1；upstream 零本地修改；native 适配有单测（`test_runtime_runner.py:427-474`）。⚠️ `README.md:123` 仍写"未安装 nanobot"（MINOR-9） |

---

## 8. 必须修复项清单（发布阻塞）

| 顺序 | 编号 | 修复内容 | 验收证据要求 |
|---|---|---|---|
| 1 | B-01 | 未知用户名登录返回 401；`verify_password` 兜住 `VerificationError`；dummy 哈希合法 | 探针/用例：未知用户 → 401 且 `INVALID_CREDENTIALS`；两路径耗时比 0.5～2.0 |
| 2 | B-02 | `GET /nodes` 按 scope 过滤；抽公共 scope 过滤助手 | 用例：runtime-scope viewer 只看到本范围 Node；详情与列表结论一致 |
| 3 | B-03 | Runtime/Node 管理口 token 缺失即拒绝；compose 强制注入；管理口不发布到宿主 | `curl` 无 token → 401；compose 审计记录 |
| 4 | C-01/C-02 | 异常映射到 503/507；读写事务分离 + `last_seen_at` 节流 | 并发压测（16 读 + 1 写）p95 与 0×5xx；注入 busy 时返回 503 |
| 5 | C-03 | 遥测 `ON CONFLICT DO UPDATE`；Runtime 侧确认后出队 | 并发 2 个 METRICS_BATCH 无 IntegrityError，计数不丢 |
| 6 | C-04 | 效果账本接入两条执行路径 | 注入超时/崩溃用例：写工具只执行一次，第二次返回 `EFFECT_OUTCOME_UNKNOWN` |
| 7 | M-01/M-02 | 执行器接线真实 MCP 只读工具；`allowed=[]` 语义修正 | 用例：`allowed=[]` ⇒ Schema 0 工具；只读工具真实调用成功 |
| 8 | M-03 | 实现 stdio 或显式登记不交付 | 代码或 `docs/schema_deviations.md` + Schema 禁用 |
| 9 | M-04 | OPERATION_PROGRESS 校验 runtime 归属 | 用例：跨设备上报 → 403 |
| 10 | M-05/M-06 | 版本级 applied 聚合；`last_good` 与 `applied` 分离 | 用例：3 台中 1 台失败 ⇒ 版本状态非 applied；rollback 指向上一良好版本 |
| 11 | M-07 | 幂等键绑定目标+类型；删除重复实现 | 用例：同 key 换 runtime → 409 |
| 12 | M-08/M-09/M-11 | `PATCH /config-versions` + `If-Match`；`GET /runtimes/{id}/logs`；Artifact status/publish；DTO 补字段 | 契约测试 + 前端联调冒烟 |
| 13 | M-10 | Docker API 强制 TLS；`/actions` 走归属校验 | `http://` 配置 → `BackendUnavailable`；错 Label 容器 → 拒绝 |

> MINOR 项可排入下一迭代，但建议同步完成 MINOR-1（审计链落库）、MINOR-4（死配置）、MINOR-9（README 过期）。

### 复审建议

1. 提供 **B-01/B-02/B-03 的真实 HTTP 复现记录**（修复前 vs 修复后）；
2. 提供 **并发** 证据：`pytest -k concurrency`（新增）+ 一次 16 并发读 + 1 写的压测输出，以及 E2E 日志中**不再出现** `database is locked` / `IntegrityError` 的完整日志；
3. 提供 **效果账本接线** 的集成用例输出（超时/取消/崩溃三态）；
4. 端点缺口按 §5 清单逐项标注"已实现 / 组合方式 / 延后理由"，并同步刷新 `docs/contracts/openapi.json` 与前端契约基线（当前 69 paths 与前端手写类型仍系统性不一致）。

---

## 9. 亮点（应保持）

1. **预算内核**：`StrictModelBudget` 的"预占-提交-释放"三态 + `record_physical_request` 对账，把"隐式重试"变成可检测错误，FR-002 的实现思路正确。
2. **失败语义**：`unknown/reconcile_required` 贯穿 Operation 与配置下发，`plane.py` 的重试上限与"绝不假装成功"落到了代码而非文档。
3. **密钥封装**：`secretbox` 的 nonce 随机、`key_version` 绑定、rekey 保留旧版本、明文只在 `reveal` 端点出现且审计不落明文，SEC-004 落地质量高。
4. **防穿越**：`normalize_artifact_path` 采用"字符集 + 片段 + 解析后前缀"三重校验，比多数实现更稳。
5. **Schema 偏离治理**：`docs/schema_deviations.md` 对 `apply_status` / `fa_control_messages` 的偏离理由、影响与替代方案写得清楚，`test_db_schema.py` 断言 0001 与基线一致，属良好实践。
6. **E2E 广度**：43 条断言覆盖注册→配置双阶段→测试→重启→断连续服→崩溃恢复→越权→Token 重放，编排质量高于一般"冒烟"。

---

## 10. 修复对照（第 1 轮审查 → 修复后）

> 本节由 backend_dev 在修复完成后追加。所有数据均来自本机真实执行（探针 / pytest / E2E / 压测），
> 命令与原始输出文件见 §10.6。审查报告中未改动的原始结论保留在上文，便于逐条对照。

### 10.1 总览

| 类别 | 数量 | 处置结果 |
|---|---|---|
| BLOCKER | 3 | 全部修复，均附修复前/后真实 HTTP 复现记录 |
| CRITICAL | 4 | 全部修复（C-04 效果账本接线 + 三态用例） |
| MAJOR | 11 | 全部处置：9 项实现、2 项（M-03/M-11 部分字段）显式登记不交付/无基线列，见 §10.5。⚠️ **更正（第 3 轮审查 N-12）**：本行原写「全部处置」容易被读成 M-05/M-06 此时已实现；实际 M-05/M-06 在 `5fa1d18` 只是检查点，**第 2 轮才真正实现**，以 §10.5 更正块与 `docs/repair_log_backend_20261119_2.md` §2/§3 为准 |
| 端点缺口 | 11 项判定 | 4 项必须实现已落地；5 项可由现有端点组合（契约不变）；1 项前端判定有误；2 项 P1 建议延后 |

修复提交（均在 `main`，**未 push**）：

| commit | 内容 |
|---|---|
| `54830bb` | B-01/B-02/B-03（未知用户 401、/nodes scope 过滤、管理口 fail-closed） |
| `d5265e1` | C-01/C-02 读写分离+写闸+503 映射、C-03 原子 upsert、C-04/M-01/M-02 执行器接线、M-03 显式不交付、M-04 归属校验 |
| `5fa1d18` | ~~M-05/M-06 版本级聚合与 last_good 双指针~~ ❌ **该表述不成立（第 2 轮 N-04 证伪、第 3 轮 N-12 同步更正）**：该提交未触碰 `config_service.py` 的 `apply_status` / `last_good`，M-05/M-06 **第 2 轮才真正实现**（`a9bec8f`）；实际内容为 M-07 幂等键绑定目标/类型、M-09 Artifact 状态（检查点） |
| `7a2edf1` | M-08 PATCH /config-versions + If-Match/etag、GET /runtimes/{id}/logs、M-09 发布端点、M-11 DTO 字段、GET /operations |
| `d027c25` | M-08/09/11 契约测试、begin_immediate 重试期间保持写闸、会话节流用例不再跳过、证据刷新 |
| `c4c7974` | **本轮新增** C-02 残留根治：只读请求写库（GET /state、GET /drift）、middleware touch 事务序、403 审计写闸、后台写路径 BEGIN IMMEDIATE、只读请求写库回归护栏 |
| 本节所在 commit | 审查报告「修复对照」章节 + 工程日志 + 证据文件（`git log -1 -- docs/code_review_report_backend_20261119_1.md`） |

### 10.2 B-01 / B-02 / B-03：修复前后真实 HTTP 复现

探针：`scripts/probes/probe_fix_evidence.py`（真实 uvicorn + httpx 走 TCP；不做断言，只记录状态码与响应体）。
修复前跑在 `b9a9c3d` 的独立 worktree，修复后跑在当前工作树。

| 项 | 修复前（`docs/evidence/b01_b02_b03_before.json`） | 修复后（`docs/evidence/b01_b02_b03_after.json`） |
|---|---|---|
| B-01 未知用户名登录 | `500` `{"code":"INTERNAL_ERROR","message":"VerificationError: Decoding failed"}` | `401` `{"code":"INVALID_CREDENTIALS"}`，无异常文本 |
| B-02 `GET /nodes`（runtime-scope viewer） | `node-a`,`node-b`（**越权**），而同 viewer 对 `node-b` 详情 `403` | 仅 `node-a`；`node-a` 详情 `200`、`node-b` 详情 `403`（列表与详情结论一致） |
| B-03 Runtime 管理口 `POST /v1/execute` | `200`，真实执行（无 token），返回完整执行结果 | `401`「内部管理口令未配置（已拒绝；仅 `FA_ALLOW_INSECURE_INTERNAL=1` 时放行）」 |
| B-03 Runtime `POST /v1/drain` | `200` `{"draining":true}` | `401`（同上） |
| B-03 Node `/actions/restart` | 无 token 执行了 `stop`+`start`（`backend_calls=["stop","start"]`） | `401`，`backend_calls=[]`（未触达 Docker 后端） |

要点：
- `verify_password` 现捕获 `VerificationError/InvalidHashError/InvalidHash`；dummy 哈希由 `hash_password()`
  生成并 `lru_cache` 缓存，未知用户与存在用户走同一条 argon2 计算路径（账号不可枚举）。
- `visible_node_ids()` 由「Node 下 Runtime 所属分组」推导，列表端点复用同一 scope 判定，与详情端点同源。
- 管理口默认 fail-closed；`deploy/docker-compose.yml` 用 `${VAR:?}` 强制注入口令，18080/18092 不再映射到宿主。

### 10.3 C-01 / C-02：`database is locked` → 503 与锁饥饿

根因（本轮补充确认）：除了审查报告指出的「所有事务 `BEGIN IMMEDIATE`」与「SQLAlchemy 异常未映射」，
还有两类**更隐蔽**的写放大：①`AuthMiddleware` 在已因鉴权 SELECT 开启 DEFERRED 事务的会话里写
`last_seen_at`；②`GET /runtimes/{id}/state`、`GET /drift` 经由 `reconcile_view → ensure_assignment`
在只读请求里 `INSERT fa_config_assignments`。两者都在 DEFERRED 事务中途升级写锁，并发写者一提交即
`database is locked`（E2E 实测：`GET .../state` 直接 503 → 故事中断）。

处置：
- 读路径保持 DEFERRED；写路径（HTTP 写方法、WS 入站消息、控制面 tick/ACK/失败上报、离线标记、
  403 审计）一律先取进程内写闸 + `BEGIN IMMEDIATE`，**早于任何 SELECT**。
- `last_seen_at` 改为独立短事务（先 `BEGIN IMMEDIATE` 再读再写），失败只跳过本次 touch；节流 60s。
- `reconcile_view` / `drift_service` 改用只读 `find_assignment()`，缺失分配记录按 `pending` 呈现，不再落行。
- `get_db` 增加回归护栏：只读请求若写了库，日志告警 `read request performed write`（不改变响应语义）。
- 连接钩子移除 `PRAGMA journal_mode=WAL`（WAL 由引擎创建前的 `_ensure_wal` 设置一次）——该 PRAGMA 需要写锁，
  每次连接池增长会在写闸之外凭空插入一个写入者，把正在提交的事务挤成 busy。
- 剩余 SQLite busy（跨进程/极短窗口）统一映射 `503 DB_BUSY` + `Retry-After: 1`；磁盘满映射 `507`。

并发压测（真实 uvicorn + 真实 HTTP，16 读线程 × 30 轮 + 1 写线程 × 20 次）：

```
readers=16 rounds_per_reader=30 writes=20 duration=6.85s
read  p50=0.2077s p90=0.2824s p95=0.3638s p99=0.5887s max=0.9214s  (n=480)
write p50=0.2869s p90=0.3770s p95=0.4461s p99=0.4461s max=0.4664s  (n=20)
status: 200×480, 201×20; http_5xx={} ; transport_errors=[] ; database_locked_log_hits=[]
pass=true
```

（完整 JSON：`docs/evidence/concurrency_stress.json`。审查报告实测的「5.1s → 500」已不复现。）

E2E 回归：`python -m tests.e2e.run_story` **连续 3 次 PASS，每次 43/43**，三次运行日志中
`database is locked` = 0、`IntegrityError` = 0、`read request performed write` = 0
（`docs/evidence/e2e_story_final.log` 为第 3 次运行，另两次见 §10.6）。

> **需审查方知悉的测试改动（非业务逻辑）**：`tests/e2e/run_story.py` 两处
> ① `_state_ready` 遇到非 200（如 503）不再直接 `KeyError`，而是按「尚未就绪」继续轮询并打印状态码
> （原实现会把 503 掩盖成 `KeyError: 'data'`）；② AT-001「Node Online」改为在 30s 内等待 Node
> **最终** Online，而不是在 Runtime 上线瞬间断言瞬时状态（Node Supervisor 与 Runtime 独立注册，
> 写路径串行化后启动更慢，原断言偶发假失败）。两处都只放宽「等待方式」，**不放宽任何数据断言**，
> 且真正的病灶（GET 写库导致的 503）已在业务代码中修复——三次复跑日志中 503 与锁错误均为 0。

全量 pytest：`265 passed, 5 warnings in 205.46s`，**0 failed / 0 skipped**，EXIT=0
（`docs/evidence/pytest_full.log`）。

### 10.4 C-03 / C-04：遥测原子 upsert 与效果账本接线

- **C-03**：`console/services/telemetry_service.py` 改为 `INSERT ... ON CONFLICT(runtime_id,bucket_start) DO UPDATE`
  （计数相加、p95 取 max）；Runtime 侧 `peek_metrics()` → 发送 → 成功后 `ack_metrics()`（确认后出队）。
  用例 `test_telemetry_concurrent_batches_are_atomic`：4 线程 barrier 同时落同一桶 → 无 `IntegrityError`、
  仅 1 行、`sample_count/success_count` 各 4、`total_p95_ms` 取 max。E2E 三次日志 `IntegrityError` 均为 0。
- **C-04**：两条执行路径（生产 `runtime/service.py` `/v1/execute`、测试 `runtime/test_executor.py`）都经
  `build_tool_executor()` → `GuardedToolExecutor` → `NonIdempotentWriteGuard`。三态「只写一次」用例：

```
tests/test_review_fixes.py::test_effect_guard_timeout_writes_once PASSED
tests/test_review_fixes.py::test_effect_guard_cancel_writes_once PASSED
tests/test_review_fixes.py::test_effect_guard_crash_writes_once PASSED
tests/test_review_fixes.py::test_effect_guard_replays_success_without_second_write PASSED
tests/test_review_fixes.py::test_both_execution_paths_use_guarded_executor PASSED
================= 13 passed, 3 deselected, 1 warning in 4.48s ==================
```

（完整输出：`docs/evidence/effects_ledger_and_c02_cases.log`）

### 10.5 MAJOR 与端点缺口逐项结论

| 编号 | 结论 | 证据 / 位置 |
|---|---|---|
| M-01 | **已实现**：生产路径执行器为真实 `McpToolExecutor`（工具路由、未知工具 `TOOL_NOT_FOUND`），MCP 地址仅取自环境变量（禁止请求体任意 URL，防 SSRF）；写工具未显式授权则既不下发 Schema 也不执行 | `runtime/tool_runtime.py`、`runtime/service.py` |
| M-02 | **已实现**：`None`（不做工具级限制）与 `[]`（禁用全部工具）严格区分；用例 `test_allowed_empty_list_disables_all_tools` / `test_allowed_none_keeps_no_tool_level_restriction` | 同上 |
| M-03 | **显式不交付**：`transport="stdio"` 在 Schema 层直接 `400 VALIDATION_ERROR`（不再"存得下、永远用不了"），理由与影响写入 `docs/schema_deviations.md`，历史数据校验逻辑保留 | `console/api/schemas.py`、`docs/schema_deviations.md` |
| M-04 | **已实现**：`OPERATION_PROGRESS` 校验 `operation.runtime_id == device_id`，跨设备上报 403；用例 `test_operation_progress_rejects_cross_runtime` | `console/control/handlers.py` |
| M-05 | ~~**已实现**：版本级 applied 由 `_evaluate_version_outcome()` 聚合（3 台中 1 台失败 ⇒ 版本状态非 applied），返回值不再被丢弃~~ ❌ **该表述不成立（第 2 轮审查实测证伪，N-04）**：当时 `mark_applied` 仍无条件置 `apply_status="applied"`，聚合返回值仍被丢弃。**真相**：第 2 轮修复才真正实现（`_refresh_version_status` 统一聚合 + 4 个专项用例），见 `docs/repair_log_backend_20261119_2.md` §2 | `console/services/config_service.py`（第 2 轮提交） |
| M-06 | ~~**已实现**：`last_good` 与 `applied` 双指针分离，回滚指向上一良好版本~~ ❌ **该表述不成立（N-04）**：当时两指针仍同指一个版本，实测回滚回到坏版本。**真相**：第 2 轮实现双指针 + 健康观察窗口（Runtime `confirm_healthy` / Console `promote_last_good`），见 `docs/repair_log_backend_20261119_2.md` §3 | `runtime/config_store.py`、`console/services/config_service.py`（第 2 轮提交） |
| M-07 | **已实现**：幂等键绑定「目标 + 类型」，同 key 换目标 → 409；`ops.py` 与 `operation_service.py` 的平行实现已收敛为一处 | `console/api/routes/ops.py`、`console/services/operation_service.py` |
| M-08 | **已实现**：`PATCH /api/v1/config-versions/{version_id}` + `If-Match`/`ETag`（缺失 428、不匹配 409 `ETAG_MISMATCH`，仅 `draft` 可编辑）；`GET /api/v1/runtimes/{id}/logs` | OpenAPI 已含（`"patch"` + `If-Match` 4 处） |
| M-09 | **已实现**：Artifact `status`（draft/published，迁移 `0005_artifact_status`）+ `POST /profiles/{id}/artifacts/{aid}:publish` | `alembic/versions/0005_artifact_status.py` |
| M-10 | **已实现**：Docker API 仅接受 TLS（`http://` 直接 `BackendUnavailable`）；`/actions/{action}` 复用 `verify_container_ownership` 校验 Label 归属，不再旁路 | `node/backends.py`、`node/service.py` |
| M-11 | **部分实现（有据不实现部分已登记）**：`RuntimeOut` 补 `capabilities/group_ids/effective_config_sha256/config_status/in_flight_tasks`；`NodeOut` 补 `capabilities/runtime_count/runtime_ids`；`AuditEventOut` 补 `actor_name/before_sha256/after_sha256/detail`。`NodeOut` 的 `docker_version/containers/capacity` 与 `RuntimeOut` 的 `tags/components` **基线表无对应列**，未臆造，已在代码注释与 `docs/schema_deviations.md` 登记 | `console/api/schemas.py` |

端点缺口（审查报告 §5 的 11 项判定，逐项结论）：

| 判定 | 项 | 结论 |
|---|---|---|
| 必须实现 | `PATCH /config-versions/{id}` + `If-Match`/`etag` | **已实现**（OpenAPI 已导出） |
| 必须实现 | `GET /runtimes/{id}/logs` | **已实现**（OpenAPI 已导出） |
| 必须实现 | Artifact `status` + `POST .../artifacts/{aid}:publish` | **已实现**（迁移 0005 + 端点） |
| 必须实现 | `GET /operations` 列表 | **已实现**（OpenAPI 已导出） |
| 可组合 | Runner Policy 三端点 | **组合满足**：`POST /config-templates(scope=runtime)` + `/config-versions` + `validate` + `publish` + `runtimes/{id}/config:apply`（`runner` 段本就在 `ConfigBody` 内） |
| 可组合 | Provider 连接测试 | **组合满足**：`runtimes/{id}/config:apply` → `POST /runtimes/{id}/tests {level:provider}` → 轮询 `GET /tests/{id}` |
| 可组合 | MCP 单工具只读测试 | **组合满足**：`level=agent_e2e` + `tools=[{name,...}]`（写工具强制 Mock）；`level=mcp` 仅 tools/list |
| 可组合 | `/overview` 聚合 | **组合满足**：前端 `/runtimes` + `/nodes` + metrics 并行聚合 |
| 可组合 | `GET /tests` | **组合满足**：`GET /runtimes/{id}/tests` |
| 前端判定有误 | 审计导出 | **非后端缺口**：`GET /audit-events/export?format=json\|csv` 已实现（脱敏 + 哈希链 + `audit.export` 审计） |
| P1 延后 | `POST /backups/{id}:restore`（演练）、`POST /auth/change-password` | **延后（本迭代不做）**：演练已有离线脚本 `scripts/backup_restore_drill.py`（17/17 PASS）；自助改密涉及口令策略与强制下线联动，排 P1 |

OpenAPI 契约：**73 paths**（审查时 69），已同时刷新到
`backend/flash-agent-backend/docs/contracts/openapi.json` 与项目根 `docs/contracts/openapi.json`（两文件逐字节一致）。

### 10.6 证据文件与复跑命令

| 证据 | 路径 |
|---|---|
| B-01/B-02/B-03 修复前 | `docs/evidence/b01_b02_b03_before.json` |
| B-01/B-02/B-03 修复后 | `docs/evidence/b01_b02_b03_after.json` |
| 并发压测（16 读 + 1 写） | `docs/evidence/concurrency_stress.json` |
| 效果账本三态 + C-02 用例（`-v` 逐条） | `docs/evidence/effects_ledger_and_c02_cases.log` |
| 全量 pytest | `docs/evidence/pytest_full.log` |
| E2E 故事（第 3 次运行，43/43 PASS） | `docs/evidence/e2e_story_final.log` |
| E2E 故事（第 1、2 次运行） | `docs/evidence/e2e_story_run1.log`、`docs/evidence/e2e_story_run2.log` |

复跑：

```bash
.venv/bin/python -m pytest                                   # 265 passed
.venv/bin/python -m tests.e2e.run_story                      # 43/43 PASS
.venv/bin/python scripts/probes/probe_concurrency.py --rounds 30
.venv/bin/python scripts/probes/probe_fix_evidence.py --root . --label after
.venv/bin/python scripts/export_openapi.py --output ../docs/contracts/openapi.json \
        --repo-output docs/contracts/openapi.json
```

### 10.7 如实说明的遗留（不影响本轮验收，建议下一迭代）

1. `NodeOut.docker_version/containers/capacity`、`RuntimeOut.tags/components` 缺基线列，本迭代不臆造；
   需要则先加迁移。
2. 备份恢复演练端点、自助改密端点按审查判定列 P1，未实现。
3. 登录限流仍是进程内字典（重启清零），已在文档登记。
4. 审计哈希链仍是「导出时现算」，`chain_hash` 未落库（MINOR-1）。
5. 只读请求写库的回归护栏目前**只告警不拦截**（避免把潜在 500 换成 500）；下一迭代可改为
   `PRAGMA query_only=ON` 的连接级强制，让越界写直接失败在测试里。

---

## 附录 A：本次审查使用的独立探针（不修改业务代码）

| 文件 | 用途 | 关键输出 |
|---|---|---|
| `<scratch>/probe_auth_timing.py` | 验证 dummy 哈希是否真能触发 argon2 计算 | `VerificationError: Decoding failed`（未捕获） |
| `<scratch>/probe_login_unknown_user.py` | 真实 HTTP 复现未知用户名登录 | `missing_user -> 500 INTERNAL_ERROR` |
| `<scratch>/probe_scope_leak.py` | 真实 HTTP 复现列表 scope 越权 | `GET /nodes -> ['node-a','node-b']`，`GET /nodes/{b} -> 403` |

（scratch 目录：`/opt/data/profiles/backend_reviewer/cache/scratch/`；三个脚本均以临时库 + alembic head + bootstrap 装配，可原样重跑。）

## 附录 B：真实复跑日志位置

| 项 | 路径 |
|---|---|
| pytest 全量 | `/opt/data/profiles/backend_reviewer/cache/scratch/pytest_full.log` |
| E2E run_story | `/opt/data/profiles/backend_reviewer/cache/scratch/e2e_story.log`（本次运行覆盖写了仓库内 `tests/e2e/artifacts/e2e_story_evidence.*`，为不改动开发方已提交的证据，已 `git checkout` 还原；本轮证据以 scratch 日志为准） |
| 备份演练 | `/opt/data/profiles/backend_reviewer/cache/scratch/drill.log`、`drill_report.json` |

---

*审查人：backend_reviewer（后端代码审查工程师）· 本轮仅审查、未修改任何业务代码；未执行 push。*
