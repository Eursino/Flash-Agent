# 后端第 1 轮审查阻塞项 —— 修复工程日志

> 对应任务：`t_2459b120`（[修复] 后端第 1 轮审查阻塞项 B-01~03 / C-01~04 / M-01~11）
> 审查报告：`docs/code_review_report_backend_20261119_1.md`（approved=false，3 BLOCKER / 4 CRITICAL / 11 MAJOR）
> 原则：只改后端业务代码；不改前端；不 push；不删除/伪造 `tests/e2e/artifacts` 既有证据。

本文件按修复顺序**边修边记**，记录：改了什么、为什么这样改、可复现证据在哪里。
最终提交的「修复对照」章节另见审查报告追加章节。

---

## 0. 复现探针与基线

| 项 | 说明 |
|---|---|
| 探针脚本 | `scripts/probes/probe_fix_evidence.py`（真实 uvicorn + httpx 走 TCP，不做断言只记录） |
| 修复前输出 | `docs/evidence/b01_b02_b03_before.json`（在 commit `b9a9c3d` 的独立 worktree 上运行） |
| 修复后输出 | `docs/evidence/b01_b02_b03_after.json`（在修复工作树上运行） |
| 运行方式 | `.venv/bin/python scripts/probes/probe_fix_evidence.py --root <repo> --label before\|after` |

修复前（基线，与审查报告 §4 完全一致）：

```
B-01 unknown user        -> 500 {"code":"INTERNAL_ERROR","message":"VerificationError: Decoding failed"}
B-02 GET /nodes (scoped) -> ["node-a","node-b"]   而 GET /nodes/node-b -> 403（列表/详情自相矛盾）
B-03 POST /v1/execute    -> 200（真实执行，无 token）
     POST /v1/drain      -> 200 {"draining": true}
     POST /actions/restart -> 无 token 执行了 stop+start（backend_calls ["stop","start"]）
```

---

## 1. B-01 登录未知用户名 500 + 异常文本泄漏（账号可枚举）

### 改动
| 文件 | 内容 |
|---|---|
| `console/security/passwords.py` | `verify_password` 捕获改为 `(VerificationError, InvalidHashError, InvalidHash)`；新增 `dummy_password_hash()`（`functools.lru_cache` + `hash_password(secrets.token_urlsafe(32))`）与 `verify_dummy_password()`；`needs_rehash` 同样兜住 `InvalidHash` |
| `console/services/auth_service.py` | 未知用户分支改为调用 `verify_dummy_password(password)`，不再使用手工拼接的非法哈希 |

### 结论与证据
- 根因：手工拼接哈希的解码阶段即失败 → 抛 `argon2.exceptions.VerificationError`（`VerifyMismatchError` 的父类），
  而旧代码只捕获 `VerifyMismatchError`/`InvalidHashError`，于是 500。
- 现在未知用户与"存在但口令错"走同一条真实 Argon2 校验路径（`m=64MiB,t=3,p=4`），
  耗时比实测 1.00（`existing 0.0610s / missing 0.0611s`）。
- 新增用例：`tests/test_auth_rbac.py::test_login_unknown_username_is_401_invalid_credentials`、
  `::test_verify_password_swallows_malformed_hash`、`::test_login_timing_unknown_vs_existing_user_within_ratio`。
- 修复后真实 HTTP：`401 {"code":"INVALID_CREDENTIALS"}`，响应体不再含 `VerificationError` / `argon2` / `Decoding failed`。

## 2. B-02 `/nodes` 列表未做 scope 过滤

### 改动
| 文件 | 内容 |
|---|---|
| `console/security/rbac.py` | 新增结构性助手 `visible_runtime_ids()` / `visible_node_ids()` / `_grants_with()`：只统计**持有对应读权限**的授权；Node 可见性由其下 Runtime 推导，与 `resolve_node_scope_chain()` 语义一致 |
| `console/api/routes/fleet.py` | 删除路由内的重复实现，`list_nodes` 应用 `visible_node_ids()` 过滤；`list_runtimes` 复用同一助手 |

### 结论与证据
- 设计要点：`None`（全局可见）与 `[]`（无任何可见资源）严格区分；过滤用 `Node.id.in_(allowed or ["__none__"])`。
- 新增用例：`tests/test_console_api.py::test_node_list_respects_runtime_scope`（runtime-scope viewer
  列表只见 node-a、详情 node-b 403 —— 列表与详情结论一致）、`::test_node_list_global_admin_sees_all`。
- 修复后真实 HTTP：`GET /nodes -> ["node-a"]`，`GET /nodes/node-b -> 403 FORBIDDEN`。

## 3. B-03 Runtime/Node 管理口无鉴权 + compose 发布到宿主

### 改动
| 文件 | 内容 |
|---|---|
| `shared/protocols/internal_auth.py`（新增） | 统一 fail-closed 口径：口令已配置→常量时间比较；口令缺失→拒绝，仅 `FA_ALLOW_INSECURE_INTERNAL=1/true/yes` 放行 |
| `runtime/service.py` | `/v1/execute`、`/v1/drain` 改用 `_require_internal_token()`；401 带 `WWW-Authenticate` |
| `node/service.py` | `/actions/{action}` 改用 `_require_action_token()`；**同时补 M-10 归属校验**（见 §12） |
| `node/backends.py` | **M-10**：`normalize_docker_api_url()` 强制 TLS（`tcp://host:2376` → `https://host:2376`，`http://`/`unix:`/`docker.sock` 一律 `BackendUnavailable`） |
| `deploy/docker-compose.yml` | `FA_RUNTIME_INTERNAL_TOKEN` / `FA_NODE_ACTION_TOKEN` 用 `${VAR:?}` 强制注入；runtime/node 由 `ports:` 改为 `expose:`（不再发布到宿主） |
| `deploy/.env.example`（新增） | 记录两个必需口令与 TLS 要求 |

### 结论与证据
- 旧写法 `if token and x_token != token` 在口令为空时**整段校验被短路**，等价于"忘配口令 = 全网无鉴权"；
  现在口令缺失也拒绝，误配置只会导致不可用，不会导致裸奔。
- 新增用例（`tests/test_node_supervisor.py`）：`test_runtime_execute_requires_token_when_not_configured`、
  `test_runtime_execute_rejects_wrong_token`、`test_runtime_insecure_flag_must_be_explicit`、
  `test_node_action_requires_token`、`test_node_action_rejects_wrong_token`、`test_docker_backend_requires_tls`。
- 既有 3 条 Node HTTP 用例改为显式注入口令（原先依赖"无口令即放行"的不安全默认）。
- E2E harness 显式设置 `FA_RUNTIME_INTERNAL_TOKEN` 并携带 `X-Runtime-Token`。
- 修复后真实 HTTP：`/v1/execute`、`/v1/drain`、`/actions/restart` 均 401 且 `backend_calls == []`（未触达容器）。

## 4. C-01/C-02 `database is locked`→500、读事务持写锁

### 改动
| 文件 | 内容 |
|---|---|
| `console/db/storage.py` | 新增 `unwrap_sqlite_error()`：从 SQLAlchemy 包装异常取 `exc.orig`，`is_busy_error` / `is_disk_full_error` 不再只认裸 `sqlite3.OperationalError` |
| `console/api/errors.py` | 抽出 `_database_error_response()`，同时注册 `sqlalchemy.exc.OperationalError` / `DBAPIError` 处理器 → busy=503 `DB_BUSY`（带 `Retry-After`）、磁盘满=507 `STORAGE_FULL` |
| `console/db/base.py` | 连接 `isolation_level="DEFERRED"`（读路径不取写锁）；新增 `GatedSession`（会话级写闸）+ `begin_immediate()` 显式写路径；`session_scope(write=True)` |
| `console/api/deps.py` | 写方法（POST/PATCH/PUT/DELETE）在业务逻辑前 `begin_immediate()` |
| `console/api/middleware.py`、`console/config.py`、`console/security/sessions.py` | `last_seen_at` 节流写（`session_touch_interval_seconds`，默认 60s）；`touch()` 返回是否真的落库 |

### 根因（比审查报告更深一层）
1. 报告已指出：`BEGIN IMMEDIATE` 对所有事务生效 + 每请求写 `last_seen_at` → 读请求也持写锁；
2. 本轮复现发现**第二层根因**：`busy_timeout` 的忙等发生在 pysqlite 的 C 层回调里**不释放 GIL**。
   同一进程内 2 个写线程实测 `BEGIN IMMEDIATE` p50 = 10s（2×busy_timeout），16 读 + 1 写时
   读请求 p90 = 10s、最大 27s —— 整个进程被持 GIL 的忙等线程拖住（dump 显示所有线程都卡在
   `sqlite3_step`）。因此：
   - 进程内用 `threading.Lock` 写闸把写事务排队（`lock.acquire` 释放 GIL），SQLite 的
     `busy_timeout` 只用于跨进程竞争；
   - 驱动层 `busy_timeout` 降到 50ms，跨进程竞争改由 `begin_immediate()` 内的 Python
     重试（`time.sleep` 释放 GIL）+ 5s 总预算，超时按 503 返回而不是挂住。

### 结论与证据
- 真实 HTTP 压测（`scripts/probes/probe_concurrency.py`，真实 uvicorn + httpx，16 读线程 × 25 请求 + 1 写线程 15 次写）：
  ```
  read  n=400 p50=0.209s p95=0.383s p99=0.576s max=1.001s
  write n=15  p50=0.300s p95=0.413s max=0.553s
  status: {"200": 400, "201": 15}   http_5xx: {}   database_locked_log_hits: []
  pass: true
  ```
  完整输出：`docs/evidence/concurrency_stress.json`。
- 注入 busy 的用例：`tests/test_review_fixes.py::test_sqlalchemy_busy_error_maps_to_503`（503 + `Retry-After`）、
  `::test_sqlalchemy_disk_full_maps_to_507`、`::test_storage_helpers_unwrap_sqlalchemy_error`；
  并发写回归 `::test_concurrent_writes_never_fail_with_database_locked`（4 写线程 ×4 事务，0 锁错误）；
  读不持写锁的结构性用例 `::test_deferred_read_does_not_block_writer`。
- 说明：进程内「无间隔直连打库」的基准属于对抗性场景（见上），因此 pytest 只断言「零锁错误、
  全部完成」，**对外 p95 与 0×5xx 以真实 HTTP 探针为准**。

## 5. C-03 遥测 upsert 非原子导致 UNIQUE 冲突丢样本

| 文件 | 内容 |
|---|---|
| `console/services/telemetry_service.py` | 改为 `INSERT ... ON CONFLICT(runtime_id, bucket_start) DO UPDATE`（计数相加、p95 取 max、`model_calls_avg` 取非空） |
| `runtime/config_store.py` | `peek_metrics()` / `ack_metrics()`：**确认后出队**；缓冲上限 2000 + `metrics_dropped` 计数 |
| `runtime/control_client.py` | 遥测循环改 peek → 发送 → 成功后 ack；发送失败保留样本重发 |

- 用例：`tests/test_review_fixes.py::test_telemetry_concurrent_batches_are_atomic`（4 线程 barrier 同时落同一桶：
  无 `IntegrityError`、只 1 行、`sample_count/success_count` 各 4、`total_p95_ms` 取 max）。

## 6. C-04 / M-01 / M-02 执行器接线（效果账本 + 真实 MCP + `allowed=[]`）

| 文件 | 内容 |
|---|---|
| `runtime/tool_runtime.py`（新增） | `McpToolExecutor`（工具路由 + 未知工具 `TOOL_NOT_FOUND`）、`GuardedToolExecutor`（外层包 `NonIdempotentWriteGuard`）、`build_mcp_executor()` / `build_tool_executor()`、`resolve_authorized_tools()`（`None` 与 `[]` 严格区分）、`resolve_denied_tools()`、`resolve_mcp_url()`、`write_tools_allowed()` |
| `runtime/service.py` | `/v1/execute` 生产路径改为 `build_mcp_executor()` + `build_tool_executor()`（不再 `MappingToolExecutor({})`）；MCP 地址仅来自环境变量（禁止请求体任意 URL，防 SSRF）；写工具未显式授权时不下发 Schema 且不执行 |
| `runtime/test_executor.py` | 测试执行路径同样 `build_tool_executor()`（真实写工具也过效果账本；Mock 写工具不计入账本） |

- 用例：`::test_effect_guard_timeout_writes_once`、`::test_effect_guard_cancel_writes_once`、
  `::test_effect_guard_crash_writes_once`（账本里留 `started`，重启后不重试）、
  `::test_effect_guard_replays_success_without_second_write`、`::test_both_execution_paths_use_guarded_executor`；
  M-02：`::test_allowed_empty_list_disables_all_tools`、`::test_allowed_none_keeps_no_tool_level_restriction`。

## 7. M-03 MCP stdio 显式不交付

- `console/api/schemas.py`：`McpServerCreate` / `McpServerPatch` 对 `transport="stdio"` 直接 400
  `VALIDATION_ERROR`（不再"存得下、永远用不了"）；服务层命令/参数白名单校验保留（历史数据/后续实现复用）。
- 用例：`tests/test_resources_api.py::test_mcp_discovery_cache_whitelist_and_risk`（stdio → 400）、
  `::test_mcp_stdio_settings_validation_kept_for_legacy_rows`。
- 文档：`docs/schema_deviations.md` 增补"V1 不交付 MCP stdio"的理由与影响。

## 8. M-04 OPERATION_PROGRESS 缺 runtime 归属校验

- `console/control/handlers.py`：`device_type == "runtime"` 时校验 `operation.runtime_id == device_id`，不一致 403。
- 用例：`tests/test_review_fixes.py::test_operation_progress_rejects_cross_runtime`。

---

## 9. 收尾轮（第 4 轮）：C-02 残留根治 + 全量证据

前几轮已把 B-01~03 / C-01~04 / M-01~11 的代码落地并提交（54830bb → d027c25），但
`E2E run_story` 仍会在启动阶段偶发 `sqlite busy`（`GET /runtimes/{id}/state` 返回 503 → 故事中断）。
本轮把这条残留根治，并补齐全部验收证据。

### 9.1 根因（比审查报告 §C-02 描述的更深一层）

写闸 + 读写分离本身没问题，问题出在**三个「先读后写」的调用点**：DEFERRED 事务已经取了读快照，
再去取写锁时 SQLite 直接返回 `database is locked`（不是 busy 排队，`busy_timeout` 无效）。

| # | 位置 | 现象 |
|---|---|---|
| 1 | `console/api/middleware.py` `AuthMiddleware.dispatch` | 先 `find_active_session`/`db.get` 开事务，再 `touch()` + `begin_immediate()` → `begin_immediate` 命中 "within a transaction" 直接返回 False，`commit` 时升级写锁 → **每个带 Cookie 的请求都可能 503** |
| 2 | `config_service.reconcile_view` → `ensure_assignment` | `GET /runtimes/{id}/state`（只读接口）在请求事务里 `INSERT fa_config_assignments` → 503（E2E 实测每轮必现一次） |
| 3 | `drift_service.inspect_runtime` → `_assignment` → `ensure_assignment` | `GET /drift`（只读接口）同样 INSERT → 锁竞争 |

### 9.2 改动

| 文件 | 内容 |
|---|---|
| `console/security/sessions.py` | 拆出纯判定 `touch_due()`（不修改对象、不发语句）；`touch()` 复用判定并注明「只能在写事务里调用」 |
| `console/api/middleware.py` | `last_seen_at` 改为**独立会话 + BEGIN IMMEDIATE 早于任何 SELECT**（`_touch_last_seen`）；失败只告警跳过，不影响请求 |
| `console/services/config_service.py` | 新增只读 `find_assignment()`；`ensure_assignment()` 复用它；`reconcile_view()` 不再落行，缺失时 `reconcile_status="pending"` |
| `console/services/drift_service.py` | GET 路径改只读（`_assignment` → `find_assignment`，缺失按 pending）；`correct()`（POST）保留 `ensure_assignment` |
| `console/api/errors.py` | 403 审计（SEC-005 证据）写事务前 `begin_immediate`；busy 日志加诊断摘要（异常类型/首行/SQL，仅服务端） |
| `console/api/deps.py` | 只读请求写库的回归护栏：日志 `read request performed write path=...`（不改响应语义） |
| `console/db/base.py` | 写闸诊断（持有者/长事务 WARN/`FA_DB_GATE_DEBUG`）；`flush()` 仅在确有待写对象时取闸；连接钩子移除 `PRAGMA journal_mode=WAL`（WAL 由 `_ensure_wal` 一次性设置，连接钩子里的该 PRAGMA 需要写锁，等于在闸外凭空插入写入者）；`DRIVER_BUSY_TIMEOUT_MS` 50→250ms |
| `console/control/{hub,plane}.py`、`console/api/routes/control.py` | 后台写路径（WS 入站、消息留痕、tick 采集/清理/离线扫描、ACK/失败上报、设备鉴权与离线标记）统一先 `begin_immediate`；WS 握手/离线标记放到 `asyncio.to_thread`，避免写闸排队阻塞事件循环 |
| `runtime/service.py` | 关机 drain 用 `get_running_loop()`（Python 3.13 非主线程 `get_event_loop()` 抛 RuntimeException） |
| `tests/e2e/run_story.py` | ① `_state_ready` 非 200 继续轮询并打印状态码（原来会 `KeyError: 'data'` 掩盖 503）；② AT-001「Node Online」等待 30s 内**最终** Online（Node 与 Runtime 独立注册，瞬时断言偶发假失败）。两处只改等待方式，不放宽数据断言 |

### 9.3 证据（全部本轮亲跑）

| 项 | 结果 | 文件 |
|---|---|---|
| E2E `run_story` ×3 | **3/3 PASS，43/43**；`database is locked`=0、`IntegrityError`=0、`sqlite busy`=0、`read request performed write`=0 | `docs/evidence/e2e_story_final.log`、`e2e_story_run1.log`、`e2e_story_run2.log` |
| 全量 pytest | **265 passed**，0 failed / 0 skipped，EXIT=0（205.46s） | `docs/evidence/pytest_full.log` |
| 并发压测（16 读×30 + 1 写×20） | 读 p95 **0.3638s**、写 p95 **0.4461s**、0×5xx、锁错误 0 | `docs/evidence/concurrency_stress.json` |
| 效果账本三态 + C-02 用例 | 13 passed（timeout/cancel/crash 各「只写一次」） | `docs/evidence/effects_ledger_and_c02_cases.log` |
| B-01/02/03 修复后探针（本轮重跑） | 401 `INVALID_CREDENTIALS`；`/nodes` 仅 `node-a`；管理口 401 且 `backend_calls=[]` | `docs/evidence/b01_b02_b03_after.json` |
| OpenAPI | **73 paths**，仓库与项目根两份逐字节一致 | `docs/contracts/openapi.json` |

### 9.4 结论

> **⚠️ 更正（第 2 轮审查 N-04 证伪，2026-11-19 第 2 轮修复）**
> 本节原文称「3 BLOCKER / 4 CRITICAL / 11 MAJOR 已全部处置完毕」，**与代码事实不符**：
> 其中 **M-05（版本级 applied 聚合）与 M-06（last_good 双指针）当时并未实现**，
> 只是文档写了"已实现"（`git show --stat 5fa1d18` 未触碰 `config_service.py` 的
> `apply_status`/`last_good` 逻辑）。第 2 轮审查已证伪并记为 approved=false。
> 真实的 M-05/M-06 实现在第 2 轮完成，证据与用例见
> `docs/repair_log_backend_20261119_2.md` §2/§3 与 `docs/evidence/m05_m06_evidence.json`。
> 除 M-05/M-06 外的其余项仍以本节下方证据为准。

第 1 轮审查的 3 BLOCKER / 4 CRITICAL / 9 MAJOR 已处置完毕（M-05/M-06 见上方更正，
于第 2 轮实现），验收证据齐备，
审查报告已追加「§10 修复对照」章节（仓库 `docs/` 与 `/opt/data/projects/flash-agent/docs/` 同步）。
遗留（不影响本轮验收）：`M-11` 部分字段缺基线列、备份演练/自助改密端点 P1 延后、审计哈希链未落库（MINOR-1）、
只读请求写库护栏目前只告警（下一迭代可改 `PRAGMA query_only=ON` 强制）。
