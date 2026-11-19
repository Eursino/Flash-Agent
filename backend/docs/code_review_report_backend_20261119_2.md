# FlashAgent 后端代码审查报告（第 2 轮 · 修复复审）

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 审查对象 | FlashAgent 后端（Console / Runtime / Node / shared / deploy / mocks / tests） |
| 仓库 | `/opt/data/projects/flash-agent/backend/flash-agent-backend`（本地 `main`，HEAD `b57c710`，工作区干净） |
| 复审范围 | 第 1 轮 B-01~03 / C-01~04 / M-01~11 逐项核销 + C-02 根治验证 + 新增代码审查（M-08/09/11 端点、0004/0005 迁移）+ 回归 + 遗留评估 |
| 复审方式 | 只读代码审查 + **独立复跑**（pytest / E2E ×3 / 并发压测 / 备份演练 / OpenAPI）+ **5 个自建探针**（不修改业务代码，脚本在 profile scratch） |
| 审查日期 | 2026-11-19 |
| 审查结论 | ❌ **不通过（approved=false）**：第 1 轮 3 BLOCKER / 4 CRITICAL 已全部真实修复；但 **M-05 / M-06 未修复**（且修复文档声明"已实现"），本轮新增 **1 个 MAJOR**（写闸在事件循环同步等待导致全站请求被阻塞）+ 8 个 MINOR |

> 说明：本报告所有结论均有代码行号或真实命令输出支撑；探针与日志路径见附录 A/B，可原样重跑。

---

## 2. 结论摘要

| 类别 | 第 1 轮 | 本轮核销结果 |
|---|---|---|
| BLOCKER | 3 | **3/3 已修复**（均有真实 HTTP 复现证据） |
| CRITICAL | 4 | **4/4 已修复**（C-02 有残留，见 N-01） |
| MAJOR | 11 | **9/11 已修复**；**M-05、M-06 未修复**（代码未变、无测试、声明与事实不符） |
| MINOR | 11 | 0 项完全修复；1 项部分修（主密钥版本顺序）；10 项未修且无逐项处置说明 |
| 新增问题 | — | **0 BLOCKER / 0 CRITICAL / 1 MAJOR / 8 MINOR** |

**approved = false** 的决定性依据：

1. **M-05 / M-06 未修复**（第 1 轮 §8「必须修复项清单」第 10 项，属发布前必须完成项）——实测见 §4.4、§4.5；
2. **N-01（新增 MAJOR）**：C-02 的写闸在 ASGI 事件循环线程里同步等待，长写事务期间把**全站**（含 `/health`）拖住，1 个 2s 的写事务即让 `/health` 从 6ms 变成 1.68s（实测），叠加"请求内备份"这类长事务会造成健康检查超时→容器重启；
3. 修复文档 §10.5 对 M-05/M-06 的"已实现"表述与代码事实不符（N-04），影响后续验收可信度，需更正后再复审。

---

## 3. 独立复跑结果（真实输出）

### 3.1 全量 pytest

```
$ .venv/bin/python -m pytest -q -p no:cacheprovider     # addopts 已含 -q，故为 -qq（不打印尾行统计）
........................................................................ [ 27%]
........................................................................ [ 54%]
........................................................................ [ 81%]
.................................................                        [100%]
EXIT=0
```

- 逐文件收集计数（`pytest --co`）合计 **265** 个用例，与进度点 **72×3+49=265** 一致；
- 进度中无 `F`/`E`/`s` 字符 ⇒ **265 passed / 0 failed / 0 skipped**；
- `EXIT=0`；warnings 5 条（1 StarletteDeprecation、1 `PytestCollectionWarning: TestRun`、3 `PytestWarning: @pytest.mark.asyncio 标在同步函数上`）；
- 定向复跑新增用例（`tests/test_review_fixes.py` + `test_m08_m11_contract.py` + `test_operation_idempotency.py` + `test_auth_rbac.py`）：**51 passed, 0 failed**（46.49s）。

✅ 与开发方声明「265 passed / 0 skipped」一致。

### 3.2 E2E `run_story`（连续 3 次，本机亲跑）

| 运行 | 用时 | PASS | FAIL | `database is locked`/`IntegrityError`/`read request performed write` | `RESULT: PASS` |
|---|---|---|---|---|---|
| 第 1 次 | 24s | **43** | 0 | 0 | ✅ |
| 第 2 次 | 24s | **43** | 0 | 0 | ✅ |
| 第 3 次 | 23s | **43** | 0 | 0 | ✅ |

- 三次均为 **43/43 PASS**，且全程 **0 次** `database is locked`、**0 次** `IntegrityError`、**0 次** `read request performed write`、**0 次** 503；
- 日志中另有 7 条 `ERROR: Traceback ... asyncio.exceptions.CancelledError`，全部来自关闭阶段嵌入 uvicorn 的 lifespan（`starlette/routing.py:668`），非请求失败（见 N-09）；
- 运行后 `tests/e2e/artifacts/*` 被重写，已 `git checkout --` 还原，仓库保持干净。

✅ 「连续 3 次 43/43、锁/IntegrityError/只读写库告警均为 0」**属实**。

### 3.3 并发压测（真实 uvicorn + 真实 HTTP，16 读 × 30 + 1 写 × 20）

```
readers=16 writes=20 rounds=30
read  n=480 p50=0.2054 p90=0.2765 p95=0.3115 p99=0.4277 max=0.5543
write n=20  p50=0.2932 p90=0.3393 p95=0.3671 p99=0.3671 max=0.4048
status_counts={"200":480,"201":20}  http_5xx={}  transport_errors=[]  database_locked_log_hits=[]
pass=true
EXIT=0 (9s)
```

✅ 优于声明（读 p95 0.36s→**0.31s**，写 p95 0.45s→**0.37s**），**0×5xx**。

### 3.4 备份恢复演练

```
$ .venv/bin/python scripts/backup_restore_drill.py --workdir <scratch>/fa-drill --report <scratch>/drill_report.json
[PASS] ×17     report.passed=true     EXIT=0
```

✅ **17/17 PASS**（在线备份、integrity/FK/表数/checksum、就地恢复、空机器恢复）。

### 3.5 OpenAPI 契约

```
paths(repo)=73   paths(project-root)=73
sha256 5d579cb8a6648dc6cf85c2292c3fcd3ca56bf13d3e106f02acc3d03c6fa0700a  (两份逐字节一致)
```

✅ **73 paths**，仓库与项目根一致，与声明相符。

### 3.6 Context Budget（16K/32K）

`tests/test_context_budget.py` 收集 **10** 个用例，全部通过（`[16384, 32768]` 参数化）。✅

---

## 4. 第 1 轮问题逐项核销

图例：✅ 已修复（有独立证据） ｜ ⚠️ 部分修复 ｜ ❌ 未修复

### 4.1 BLOCKER

| 编号 | 结论 | 独立证据 |
|---|---|---|
| **B-01** 未知用户名 500 + 异常文本 | ✅ | 代码：`console/security/passwords.py:52-61` 捕获 `(VerificationError, InvalidHashError, InvalidHash)`；`:64-76` dummy 哈希由 `hash_password()` 真实生成并 `lru_cache`；`auth_service.py:30-35` 未知用户走 `verify_dummy_password` 后抛 401。真实 HTTP 探针：`b01_unknown_user: status=401 code=INVALID_CREDENTIALS`，响应体无 `VerificationError`/`argon2`/`Decoding failed`。用例 `test_login_unknown_username_is_401_invalid_credentials` 等通过 |
| **B-02** `/nodes` 列表 scope 失效 | ✅ | 代码：`console/security/rbac.py:152-197` 新增 `_grants_with`/`visible_runtime_ids`/`visible_node_ids`（`None`=全局、`[]`=无可见），`fleet.py:120-136` 列表应用；详情仍走 `require_scoped`。真实 HTTP 探针（runtime-scope viewer）：`GET /nodes → ["node-a"]`、`node-a 详情 200`、`node-b 详情 403 FORBIDDEN`、`GET /runtimes → ["runtime-a"]`。列表与详情结论一致 |
| **B-03** Runtime/Node 管理口无鉴权 | ✅ | 代码：`shared/protocols/internal_auth.py:35-43` 口令缺失即拒绝（仅 `FA_ALLOW_INSECURE_INTERNAL=1/true/yes` 放行），`runtime/service.py:70-78,202,353`、`node/service.py:32-38,145` 统一使用；`deploy/docker-compose.yml:98,125` 用 `${VAR:?}` 强制注入，`:100-101,131-132` 由 `ports:` 改为 `expose:`（不再发布宿主）。真实 HTTP 探针：`/v1/execute → 401`、`/v1/drain → 401`、`/actions/restart → 401` 且 `backend_calls=[]` |

### 4.2 CRITICAL

| 编号 | 结论 | 独立证据 |
|---|---|---|
| **C-01** DB 异常未映射（500 而非 503/507） | ✅ | `console/db/storage.py` 新增 `unwrap_sqlite_error`；`console/api/errors.py:60-93,153-160` 注册 `sqlalchemy.exc.OperationalError` / `DBAPIError` → busy=503 `DB_BUSY`+`Retry-After: 1`、磁盘满=507 `STORAGE_FULL`。用例 `test_sqlalchemy_busy_error_maps_to_503` / `test_sqlalchemy_disk_full_maps_to_507` / `test_storage_helpers_unwrap_sqlalchemy_error` 通过；E2E 三次 0 次 locked/503 |
| **C-02** 读写不分离 + 写锁饥饿 | ✅（有残留，见 N-01） | `console/db/base.py:141-145` 连接 `DEFERRED`；`:345-370` 会话级写闸；`:398-451` `begin_immediate()` + Python 重试；`:485-500` 事务结束释放闸；`deps.py:23-56` 写方法先取闸、只读写库告警；`middleware.py:109-144` `last_seen_at` 独立会话 + 节流；`config_service.reconcile_view`/`drift_service` 改只读 `find_assignment`；`plane.py:142,408,452`、`hub.py:285,326`、`control.py:35,50` 后台写路径先 `begin_immediate`。实测：E2E ×3 的 `read request performed write`=0、`database is locked`=0；并发 0×5xx。**残留**：`middleware.py:116` 与 `errors.py:188` 在事件循环线程同步取闸 → N-01 |
| **C-03** 遥测非原子 upsert | ✅ | `telemetry_service.py:45-110` 改 `INSERT ... ON CONFLICT(runtime_id,bucket_start) DO UPDATE`（计数相加、p95 取 max）；`runtime/config_store.py:290-313` `peek_metrics`/`ack_metrics`（确认后出队、缓冲上限 2000 + `metrics_dropped`）；`control_client.py:389-411` peek→发送→成功 ack。用例 `test_telemetry_concurrent_batches_are_atomic` 通过；E2E 三次 `IntegrityError`=0 |
| **C-04** 效果账本未接线 | ✅ | `runtime/tool_runtime.py:99-183`（`GuardedToolExecutor` + `build_tool_executor`）；`runtime/service.py:262-271`（生产 `/v1/execute`）与 `runtime/test_executor.py:197-209`（测试路径）共用。三态用例 `test_effect_guard_{timeout,cancel,crash}_writes_once` / `replays_success_without_second_write` / `test_both_execution_paths_use_guarded_executor` 全部通过；自建探针确认生产路径真实走 MCP 且工具只执行 1 次（见 §4.6） |

### 4.3 MAJOR（逐项）

| 编号 | 结论 | 独立证据 / 说明 |
|---|---|---|
| **M-01** 生产路径工具列表为空 | ✅ | `runtime/service.py:240-275` 用 `build_mcp_executor()`（MCP 地址仅取自 `FA_MCP_URL`/`FA_MOCK_MCP_URL`，禁止请求体任意 URL）；`tool_runtime.py:77-96` 未知工具 `TOOL_NOT_FOUND`。**自建端到端探针**（真实 uvicorn：mock-mcp + mock-llm + runtime，真实 TCP）：`POST /v1/execute 200`，`tool_results=[{name:"search_docs", is_error:false}]`，`mock-mcp calls=1` ⇒ 生产路径真实调用 MCP |
| **M-02** `allowed=[]` fail-open | ✅ | `tool_runtime.py:52-64` 严格区分 `None`/`[]`。同一探针：配置 `tools.allowed=[]` 后，发给模型的 `tools=[]`、`tool_rounds=0`、mock-mcp 调用数不变 ⇒ 全部工具被禁用。用例 `test_allowed_empty_list_disables_all_tools` / `test_allowed_none_keeps_no_tool_level_restriction` 通过 |
| **M-03** MCP stdio 未实现 | ✅（显式不交付） | `console/api/schemas.py:575-584,596-603` 对 `transport="stdio"` 直接 400 `VALIDATION_ERROR`；`docs/schema_deviations.md`「未交付能力」登记理由/影响。⚠️ 但 `sse` 仍被放行而未实现（N-02） |
| **M-04** `OPERATION_PROGRESS` 缺归属校验 | ✅ | `console/control/handlers.py:336-340` `device_type=="runtime"` 时校验 `operation.runtime_id == device_id`，不一致 403。用例 `test_operation_progress_rejects_cross_runtime` 通过 |
| **M-05** 版本级 applied 以单台为准 | ❌ **未修复** | 见 §4.4：`config_service.py:673` 仍无条件 `version.apply_status = "applied"`，`:677` 仍丢弃 `_evaluate_version_outcome()` 返回值（`:713-724` 只计算不落库）。实测 3 台中仅 1 台应用 ⇒ 版本状态 `applied` |
| **M-06** `last_good ≡ applied` | ❌ **未修复** | 见 §4.5：`config_service.py:655,666` 仍 `last_good_version_id = version.id`；`runtime/config_store.py:126` 仍 `last_good = entry`。无健康观察窗口、无双指针推进逻辑 |
| **M-07** 幂等键未绑定目标/类型 | ✅ | `operation_service.py:107-181` 唯一实现 + `_assert_idempotent_target`（`runtime_id`/`node_id`/`operation_type` 任一不一致 → 409 `IDEMPOTENCY_KEY_CONFLICT`）；`ops.py:151-205` 删除平行实现，`prepare_params` 仅新建时回调（重放不重复备份/审计）。`tests/test_operation_idempotency.py` 9 个用例通过 |
| **M-08** 配置草稿 PATCH+If-Match / Runtime 日志 | ✅ | `configs.py:185-225` `PATCH /config-versions/{id}`（仅 `draft`；缺 `If-Match`→428 `PRECONDITION_REQUIRED`；不匹配→409 `ETAG_MISMATCH`；返回 `ETag` 头 + 审计 `config.version.update` before/after sha）；`config_service.update_version:159-213`；`fleet.py:246-311` `GET /runtimes/{id}/logs`（audit + operation 事件摘要、scope 校验、`level`/`before`/`limit` 校验、**不回显 detail_json**）。`test_m08_m11_contract.py` 4 个 PATCH 用例 + 2 个 logs 用例通过 |
| **M-09** Artifact 无 status/发布端点 | ✅ | 迁移 `0005_artifact_status`（`status`+`published_at`，历史行回填 `published`）；`resource_service.py:145-213`（新建默认 `draft`、`publish_artifact`、`effective_artifact`）；`resources.py:180-199` `POST /profiles/{id}/artifacts/{aid}:publish`（校验 artifact 属该 profile，404 不泄漏存在性，审计）。用例 `test_artifact_publish_gates_effective_version` 通过。⚠️ `effective_artifact()` 全仓无调用方（N-05） |
| **M-10** Docker API 未强制 TLS / `/actions` 旁路 | ✅ | `node/backends.py:34-55` `normalize_docker_api_url`（`http://`/`unix:`/`docker.sock` 一律 `BackendUnavailable`，`tcp://`→`https://`）；`node/service.py:50-69,147` `/actions/{action}` 先 `_verify_action_ownership`（复用 `verify_container_ownership`）再执行 |
| **M-11** DTO 字段缺口 | ⚠️ 部分修复 | `schemas.py:95-133` `NodeOut` 补 `capabilities/runtime_count/runtime_ids`、`RuntimeOut` 补 `capabilities/group_ids/effective_config_sha256/config_status/in_flight_tasks`；`:409-427` `AuditEventOut` 补 `actor_name/before_sha256/after_sha256/detail`；`fleet.py:59-140` 实时计算。**未实现**：`NodeOut.docker_version/containers/capacity`、`RuntimeOut.tags/components`（基线无列）。⚠️ 修复文档称"已在代码注释与 `docs/schema_deviations.md` 登记"，实际**只在代码注释**，deviations 文档未登记（N-03） |

### 4.4 M-05 未修复（实测）

自建探针 `probe_m05_m06.py`（临时库 + alembic head + bootstrap；1 个 runtime_group 下 3 台 Runtime；发布同一版本）：

```
[M-05] publish affected runtimes = 3 (expect 3)
[M-05] runtimes applied = 1/3
[M-05] version.apply_status = 'applied'  lifecycle = 'applied'
[M-05] EXPECTED: 'applying' (partial) —— 2/3 台尚未应用
RESULT M-05=FAIL(unfixed)
```

代码事实：

```python
# console/services/config_service.py:672-677
version.apply_status = "applied"          # 单台应用即置版本级 applied
version.applied_at = now
db.add(version); db.flush()
_evaluate_version_outcome(db, version.id) # 返回值仍被丢弃（第 1 轮即为此问题）
```

- `_evaluate_version_outcome()`（`:713-724`）返回 `applied/applying/None`，但全仓**唯一调用点**是 `:677`，返回值未被使用 ⇒ 该函数仍是死代码；
- 没有任何迁移/定时任务/其他写点会重算 `apply_status`（`grep -rn apply_status console/` 全部写点已核对）；
- `tests/test_config_center.py:112-141` 只测"单台 + 单 Runtime"，因此无法暴露该缺陷；也没有 M-05 的回归用例（`grep -rn "M-05" tests/` 无命中）。

> 兼容性说明：正确的聚合修复**不会**使既有用例失败（单台时聚合结果仍为 `applied`）。

### 4.5 M-06 未修复（实测）

同一探针（v1 已应用 → 再应用 v2，v2 视为"应用成功后运行异常"）：

```
[M-06] after applying v2: applied=True, last_good_is_v2=True, last_good_is_v1=False
[M-06] rollback(no target) -> target_version_id==v2 (bad version)? True
RESULT M-06=FAIL(unfixed)
```

代码事实：

```python
# console/services/config_service.py:653-666
runtime.applied_version_id = version.id
runtime.last_good_version_id = version.id      # 仍与 applied 同指
assignment.applied_version_id = version.id
assignment.last_good_version_id = version.id   # 同上

# runtime/config_store.py:125-126
self._config["applied"] = entry
self._config["last_good"] = entry              # 仍与 applied 同一 entry
```

- `grep -rn "last_good" --include=*.py` 未发现任何"健康观察窗口后推进"或"previous_applied 记为 last_good"的逻辑；
- `apply_config()` 虽接收 `previous_version_id`，但只写入 `history`，不用于 `last_good`；
- 无 M-06 回归用例（`grep -rln "last_good" tests/` 命中的文件均为旧有用例，没有双指针断言）。

### 4.6 M-01/M-02 生产路径端到端探针（真实三进程）

```
[M-01] /v1/execute status=200 keys=[budget, engine, error, final_content, metadata, mode, state, stop_reason, succeeded, tool_results, tools_used, trace, user_message]
[M-01] tool_results=[{"call_id":"call_e6d3a835","name":"search_docs","is_error":false,"error_code":null,"elapsed_ms":0}]
[M-01] mock-mcp calls=1 names=['search_docs']
[M-02] (tools.allowed=[]) status=200 tools sent to model = []  mock-mcp calls total = 1 (unchanged)
RESULT M-01=PASS M-02=PASS
```

### 4.7 回归抽查：403 审计与请求会话写闸是否会互相等待

第 1 轮 C-02 的修复引入"写请求先取闸"，而 403 审计（SEC-005）另开会话再取闸。为排除死锁/超时，自建探针（viewer 无 `NODES_WRITE` 时 `POST /api/v1/nodes`）：

```
[403-audit] status=403 elapsed=0.312s body=FORBIDDEN
[403-audit] denied audit rows before=0 after=1 delta=1
RESULT 403_audit=PASS
```

✅ 无阻塞、审计正常落库（E2E AT-012 的 403 审计断言同样通过）。

---

## 5. 新发现问题

### 🔴 BLOCKER

无。

### 🟠 CRITICAL

无。

### 🟡 MAJOR

#### N-01 写闸在 ASGI 事件循环线程同步等待：长写事务期间全站请求（含 `/health`）被阻塞

- 位置：
  - `console/api/middleware.py:114-116`：`AuthMiddleware.dispatch`（async）**同步**调用 `self._touch_last_seen(...)`，而 `_touch_last_seen` 内部 `begin_immediate(db)`（`console/db/base.py:398-451`）会阻塞等待进程内写闸，最长 `LOCK_RETRY_TOTAL_SECONDS + 1.0 = 6s`；
  - `console/api/errors.py:184-201`：403 审计 `_record_denied` 同样是**同步** `begin_immediate(db)`，由 async 异常处理器直接调用。
- 描述：写闸是**进程级单锁**（`base.py:65` `_WRITE_GATE = threading.Lock()`）。上述两处在**事件循环线程**里等待该锁，等待期间整个 ASGI 事件循环停摆 ⇒ 所有并发请求（包括不需要写闸的只读请求与 `/health`）一起排队。
- 实测（自建探针 `probe_hol_health.py`：另一线程 `BEGIN IMMEDIATE` 并持有 2s，故意让 `session_touch_interval_seconds=0` 使请求触发 touch）：

  ```
  [hol] /health baseline = 0.006s
  [hol] touch request elapsed = 1.988s
  [hol] /health during block status=200 elapsed = 1.682s
  RESULT STALLED(all requests)
  ```

- 影响：
  1. 任一长写事务（最典型的是 `POST /backups` 与升级前在线备份：`ops.py:221-224` / `:153-159` 在**请求事务内**执行 `sqlite3.Connection.backup` 全库复制，`backup_service.py:57`，闸一直被持有）会让**所有**请求（含 `/health`、`/ready`）在事件循环层面停摆；
  2. 容器编排的健康检查超时（compose 已配 `interval: 15s / timeout: 4s`）会触发**重启**，而重启会打断正在进行的备份 ⇒ 与 C-05「备份 fail-closed」的初衷冲突；
  3. 生产默认 `session_touch_interval_seconds=60` 时，每个会话每分钟至少触发一次；任何被拒绝的写请求（403）也会触发一次。
- 修复建议（任一或组合）：
  1. 把 `_touch_last_seen` 与 `_record_denied` 放进 `starlette.concurrency.run_in_threadpool` / `asyncio.to_thread`（与 `plane.py`、`control.py` 现有做法一致）；
  2. 活跃时间 touch 改为"非阻塞尝试"：`_WRITE_GATE.acquire(blocking=False)` 失败即跳过本次 touch（活跃时间本就是可丢的审计信息），403 审计则用短超时（如 200ms）+ 队列化重试；
  3. 长操作（备份/导入/指标清理）移出请求事务：用独立会话，且不要在整个文件复制期间持有写闸。

### 🟢 MINOR

#### N-02 `sse` MCP 传输被 Schema 放行，但 Runtime 侧未实现，且文档声称"已完整可用"
- `schemas.py:569,589` 允许 `transport="sse"`；`runtime/mcp_client.py:80-95` 只有 `POST {base_url}/mcp` 的 JSON-RPC，没有任何 SSE 事件流实现；`docs/schema_deviations.md`「未交付能力」写"HTTP/SSE 传输已完整可用"。
- 影响：与 M-03 同类陷阱（"配置存得下、实际用不了"）；SSE 服务器可被发现但 `tools/call` 走错协议。
- 建议：Schema 同步禁用 `sse`，或明确"streamable HTTP 即 http 传输"并修正文档表述。

#### N-03 `docs/schema_deviations.md` 未登记 0004 / 0005 迁移与 M-11 缺列
- 迁移 `0004_m3_resources`（新表 `fa_canary_releases` + 审计触发器）、`0005_artifact_status`（`status`/`published_at` + 回填）均已落地，但偏离说明只写到 `0002`/`0003`；M-11 未实现的 `docker_version/containers/capacity/tags/components` 也只在代码注释里说明。
- 建议：补 0004/0005 章节与"未交付列"清单（这是第 1 轮点名要求"写进 schema_deviations"的项）。

#### N-04 修复文档 §10.5 与代码事实不符（M-05/M-06）
- `docs/repair_log_backend_20261119_1.md` §9.4 与审查报告 §10.1/§10.5 称"M-05/M-06 已实现"；`git show --stat 5fa1d18` 显示该提交只改 `ops.py/schemas.py/models.py/0005/operation_service.py/tests`，**未触碰** `config_service.py` 或 `runtime/config_store.py` 的 last_good/apply_status 逻辑（`git diff b9a9c3d..HEAD -- console/services/config_service.py` 只含 M-08/C-02 改动）。
- 建议：更正文档并补 M-05/M-06 的真实修复与用例。

#### N-05 `effective_artifact()` 无调用方，Artifact 无投递链路
- `resource_service.py:200-213` 定义后全仓无引用；`grep -rn "ProfileArtifact"` 说明 artifacts 只被资源 API 读写，没有下发到 Runtime 的路径。
- 影响：UI-08「草稿不影响线上」在**注册表语义**上成立，但端到端无法验证；`effective_artifact` 属死代码。

#### N-06 Hub 内存注册表重启影响未进项目文档
- 第 1 轮建议"在文档中补 Console 重启后 offline 抖动属预期"，实际只有**审查报告** §7.1 提到，`docs/deployment.md` 未补；重连自动 reconcile 也未实现（人工 `POST /operations/{id}/reconcile` 仍是唯一手段）。

#### N-07 部署：compose 仍未注入 `FA_MASTER_KEY`
- `deploy/` 全目录无 `FA_MASTER_KEY`（第 1 轮 §2.6 已记录，本轮未变）⇒ compose 部署下 Secret 接口会 503；`FA_RUNTIME_INTERNAL_TOKEN`/`FA_NODE_ACTION_TOKEN` 已按 B-03 强制注入，但 Console 容器也没有拿到这两个值（Console 不直接调用管理口，暂不影响功能，但排障时容易误判）。

#### N-08 列表端点 N+1 查询（M-11 新增字段引入）
- `fleet.py:59-76 _node_dict` 每行 1 次 runtime 查询；`fleet.py:78-140 _runtime_dict` 每行 5 次查询（group_ids / desired version / 2×count）。`GET /runtimes?page_size=100` ⇒ 约 500+ 次查询。SQLite 本地尚可（压测 p95 0.31s 主要来自这里），但属可预期的扩展瓶颈。
- 建议：批量 `IN` 查询或 `selectinload`。

#### N-09 E2E 日志关闭阶段 7 条 `CancelledError` 噪声 + 测试卫生未清
- 每次 E2E 结束都有 7 条 `ERROR: Traceback ... asyncio.exceptions.CancelledError`（lifespan 关闭），会掩盖真实错误；
- MINOR-10 未处理：`tests/test_node_security.py:124,148,153` 3 处 `@pytest.mark.asyncio` 标在同步函数上（warnings 仍在）、`TestRun` 仍触发 `PytestCollectionWarning`。

#### N-10 效果账本无容量上限
- `runtime/effects.py:EffectLedger._entries` 只增不减（`_persist` 全量重写），长期运行会无限增长（每次写工具一个新 key）。建议加 TTL/容量上限（与 C-03 的 `MAX_METRICS_BUFFER=2000` 同类处理）。

---

## 6. MINOR 11 项处置状态核对

| # | 第 1 轮 MINOR | 状态 | 说明 |
|---|---|---|---|
| 1 | 审计哈希链"导出时现算"、未落库锚定 | ❌ 未修 | `docs/repair_log` §10.7-4 已如实登记为遗留；可接受但需排期 |
| 2 | 主密钥版本顺序未校验 | ⚠️ 部分修 | `secretbox.py:85-86` 只校验 `<=0` 与 `==current`，**仍允许 `previous_version > current_version`**，`current_key()` 的 `max(resolved)` 会选中上一版密钥加密 —— 原建议"断言 previous < current"未落实 |
| 3 | 登录限流为进程内字典 | ❌ 未修 | 已在文档登记（§10.7-3），可接受 |
| 4 | `session_secret` 死配置 | ❌ 未修 | `console/config.py:23,71-76,91` 仍只做长度/默认值校验，实际未参与会话签名 |
| 5 | bootstrap 口令未过强度校验 | ❌ 未修 | `console/db/bootstrap.py:70` 仍直接 `hash_password` |
| 6 | MCP 发现是 SSRF 面 | ❌ 未修 | `resources.py:355-400` discovery 仍直接请求任意 `endpoint`，无私有网段/重定向拦截（需全局 `MCP_WRITE`，风险受限） |
| 7 | `config_drift`/`upgrade_readiness` 无 scope 过滤 | ❌ 未修 | `governance.py:28-34,56-61` 仍只有 `require(CONFIGS_READ/RUNTIMES_READ)`，`drift_service.scan()` 返回全部 Runtime |
| 8 | Runtime 缺 `provider.base_url` 仍静默回退 | ❌ 未修 | `runtime/service.py:214-217` 仍 `or os.environ.get(...) or "http://mock-llm:8090/v1"` |
| 9 | README 过期（"未安装 nanobot"） | ❌ 未修 | `README.md:127` 仍写"本环境未安装"（实际 venv 内为锁定基线 0.4.1） |
| 10 | 测试卫生 | ❌ 未修 | 见 N-09 |
| 11 | `openapi_url` 三目冗余 | ❌ 未修 | `console/main.py:65` 两分支同值，生产仍暴露 `/openapi.json` |

> 结论：11 项 MINOR 中 **0 项完全修复、1 项部分修复（MINOR-2）、10 项未修**；修复文档没有给出逐项处置表（只有 §10.7 的 5 条笼统遗留说明），不满足任务书"未修项需有合理说明"的要求。

---

## 7. 遗留能力评估

| 项 | 结论 |
|---|---|
| M-03 stdio 显式不交付 | ✅ **已落实**：Schema 层 400 拒绝（`schemas.py:575-584,596-603`）+ `schema_deviations.md` 登记理由与影响；`test_mcp_discovery_cache_whitelist_and_risk` / `test_mcp_stdio_settings_validation_kept_for_legacy_rows` 通过。⚠️ 相邻问题见 N-02（sse） |
| Hub 内存注册表重启影响 | ❌ **未落实文档化**：仅存在于审查报告 §7.1，`docs/deployment.md` 未补"重启后 offline 抖动属预期 / unknown Operation 需人工 reconcile"；重连自动对账未实现（第 1 轮标注为建议项，可接受） |
| 备份恢复演练端点 / 自助改密 | 按第 1 轮判定为 P1 延后，未实现（可接受，但应在验收记录中保留该结论） |
| 只读请求写库护栏 | 目前"只告警不拦截"（`deps.py:45-51`），与修复文档 §10.7-5 一致；建议下一迭代改 `PRAGMA query_only=ON` 的连接级强制 |

---

## 8. 开发方声明核对

| 声明 | 核实结果 |
|---|---|
| E2E 连续 3 次 43/43 PASS，锁/IntegrityError/busy/只读写库告警均为 0 | ✅ **属实**（本机三次亲跑，见 §3.2） |
| 全量 pytest 265 passed / 0 skipped | ✅ **属实**（265 收集、265 通过、EXIT=0） |
| 并发 16 读 + 1 写：p95 读 0.36s / 写 0.45s，0×5xx | ✅ **属实且略优**（读 p95 0.3115s / 写 p95 0.3671s） |
| 效果账本三态只写一次 13 passed | ✅ **属实**（相关 4 个测试文件 51 passed，含三态用例） |
| B-01/02/03 修复后 401 / scope 过滤 / 管理口 401 | ✅ **属实**（独立探针复现） |
| OpenAPI 73 paths，仓库与项目根一致 | ✅ **属实**（73 / sha256 一致） |
| **§10.5 M-05/M-06 已实现** | ❌ **不属实**（见 §4.4/§4.5、N-04） |
| **§10.5 M-11 "已在 schema_deviations.md 登记"** | ❌ **不属实**（只在代码注释，见 N-03） |
| **§10.1 "MAJOR 全部处置：9 项实现"** | ⚠️ 表述与事实不符：仅 9 项 MAJOR 真正修复，M-05/M-06 未修 |

---

## 9. 复审建议（按优先级）

1. **P0 — M-05**：`mark_applied` 后必须把 `_evaluate_version_outcome()` 的返回值写回 `version.apply_status`（`applied` 仅当全部目标 Runtime 均已应用；部分成功为 `applying`），或明确新增 `partial` 状态并同步契约；补"3 台中 1 台失败/1 台成功"的用例。
2. **P0 — M-06**：`applied` 与 `last_good` 分离：`last_good` 只在健康观察窗口（或下一次成功应用前）推进，`apply_config` 不再同时写两指针；补"应用成功后运行异常 → 不带目标回滚应回到上一良好版本"的用例。
3. **P0 — N-01**：把 `_touch_last_seen` / `_record_denied` 移出事件循环（`run_in_threadpool` 或非阻塞取闸），并把备份/导入类长操作移出请求事务；补"长写事务期间 `/health` 不受影响"的回归用例。
4. **P1 — N-04/N-03**：更正修复文档 §10 的 M-05/M-06/M-11 表述；补齐 `schema_deviations.md` 的 0004/0005/未交付列登记。
5. **P1 — N-02**：Schema 与实现对齐（禁用 `sse` 或实现 SSE 客户端），并修正"HTTP/SSE 已完整可用"的表述。
6. **P2 — MINOR 清账**：至少完成 MINOR-2（主密钥版本断言）、MINOR-7（drift/readiness scope）、MINOR-9（README）、MINOR-10（测试卫生），其余在文档里给逐项处置说明。

---

## 10. 亮点（应保持）

1. **B-01 修得干净**：dummy 哈希由真实 `hash_password()` 生成 + `lru_cache`，异常在 `verify_password` 内统一收敛，账号枚举面消除（耗时比实测 1.00）。
2. **B-02 结构化收敛**：`visible_runtime_ids`/`visible_node_ids` 抽到 RBAC 层，`None` vs `[]` 语义清晰，列表与详情同源，避免"逐端点手写"复发。
3. **C-01/C-02 的根因分析到位**：识别出"pysqlite 忙等不释放 GIL"这一层，用进程内写闸 + 驱动短忙等 + Python 重试替代长 busy_timeout；E2E/压测数据支持该结论。
4. **C-03 的"确认后出队"** 与缓冲上限 + 丢弃计数，把遥测的丢失语义显式化。
5. **M-07 实现收敛**：幂等判定唯一入口 + 目标/类型绑定 + `prepare_params` 只在新建立时回调，重放不产生重复备份/审计。
6. **M-10 双管齐下**：Docker API 强制 TLS + `/actions` 旁路补归属校验，且保留 `NoopBackend` 便于测试。

---

## 附录 A：本轮自建探针（不修改业务代码）

| 文件 | 用途 | 关键输出 |
|---|---|---|
| `<scratch>/r2/probe_m05_m06.py` | M-05（3 台仅 1 台应用）、M-06（last_good 双指针） | `version.apply_status='applied'`（1/3）；`last_good_is_v2=True`；`RESULT M-05=FAIL M-06=FAIL` |
| `<scratch>/r2/probe_m01_prod_execute.py` | M-01/M-02：真实 mock-mcp + mock-llm + runtime 三进程，`POST /v1/execute` | `mock-mcp calls=1 search_docs`；`allowed=[]` 时 `tools=[]`；`RESULT M-01=PASS M-02=PASS` |
| `<scratch>/r2/probe_403_audit.py` | 403 审计与请求会话写闸是否互等 | `403 0.312s`、`denied audit delta=1` |
| `<scratch>/r2/probe_hol_health.py` | 写闸在事件循环同步等待的全站阻塞 | `/health` 基线 0.006s → 阻塞期 1.682s |
| （复用）`scripts/probes/probe_fix_evidence.py` | B-01/02/03 真实 HTTP | `401 INVALID_CREDENTIALS` / `["node-a"]` / 管理口 401 + `backend_calls=[]` |
| （复用）`scripts/probes/probe_concurrency.py` | 16 读 + 1 写压测 | 0×5xx、0 锁错误 |

> scratch 目录：`/opt/data/profiles/backend_reviewer/cache/scratch/r2/`（可原样重跑）。

## 附录 B：本轮真实复跑日志

| 项 | 路径 |
|---|---|
| 全量 pytest | `r2/pytest_full.log` |
| 用例收集计数 | `r2/collect.log` |
| 定向用例（51 passed） | `r2/targeted.log` |
| E2E ×3 | `r2/e2e_run1.log`、`r2/e2e_run2.log`、`r2/e2e_run3.log` |
| 并发压测 | `r2/concurrency_stress.json`、`r2/concurrency_stdout.log` |
| 备份演练 | `r2/drill.log`、`r2/drill_report.json` |
| B-01/02/03 探针输出 | 终端输出（§4.1），可复现命令见附录 A |
| 写闸阻塞探针 | `r2/gate_block.log` |

---

*审查人：backend_reviewer（后端代码审查工程师）· 本轮仅审查、未修改任何业务代码；未执行 push。*

---

## 11. 第 2 轮修复对照（开发方回填，2026-11-19）

> 本章节由 backend_dev 在第 2 轮修复后追加；上文 §1~§10 为审查方原始结论，未改动。
> 每条结论都对应本轮**真实执行**的输出（证据文件与用例名可复跑），未跑通的不写成已修复。
> 完整的修复过程、根因与未修项理由见 `docs/repair_log_backend_20261119_2.md`。

### 11.1 逐项对照

| 编号 | 审查结论 | 本轮处置 | 可复跑证据 |
|---|---|---|---|
| M-05 | ❌ 未修复（1/3 应用即 applied） | ✅ 已修复：`mark_*` 统一走 `_refresh_version_status()`，版本级状态 = 全部目标 Runtime 聚合（全 applied ⇒ applied；任一失败 ⇒ failed；部分在途 ⇒ applying；无目标 ⇒ 保持） | `docs/evidence/m05_m06_evidence.json`（`applying → applying → applied`、`failed`、重试 `applied`）；`tests/test_review_r2_fixes.py::test_m05_partial_apply_is_not_version_applied` / `test_m05_partial_failure_marks_version_failed` / `test_m05_single_target_still_applies` |
| M-06 | ❌ 未修复（last_good ≡ applied，回滚回坏版本） | ✅ 已修复：双指针分离 + 健康观察窗口。Console `mark_applied` 不再写 `last_good`（仅首版设基线），新增 `promote_last_good()`；Runtime `apply_config` 只写 `applied`，新增 `confirm_healthy()` / `mark_unhealthy()` / `rollback_to_last_good()`，控制客户端在窗口（`FA_CONFIG_HEALTH_WINDOW_SECONDS`，默认 30s）后推进并随心跳上报 | 同上（坏版本 → `last_good` 不变 → 回滚目标 = 上一良好版本）；E2E `AT-007` 两条断言；`test_m06_*`（4 个） |
| N-01 | 🔴 MAJOR：写闸在事件循环同步等待，`/health` 6ms → 1.68s | ✅ 已修复：`AuthMiddleware` 的 last_seen 写与 403 审计改 `run_in_threadpool`；可丢弃写改用 `try_begin_immediate(timeout=0.2)`（取不到即跳过）；业务写仍走 `begin_immediate` | `docs/evidence/n01_write_gate_hol_before.json`：`/health` 写事务期间 p95 **1862.888ms**（基线 3.156ms，590×）→ `..._after.json`：p95 **3.314ms**（1.0×）；`test_n01_*`（3 个） |
| N-02 | MINOR：`sse` 放行但未实现 | ✅ Schema 层同时拒绝 `stdio`/`sse`；文档更正「HTTP/SSE 已完整可用」的错误表述 | `test_minor_n02_sse_transport_rejected`；`docs/schema_deviations.md` |
| N-03 | MINOR：`schema_deviations.md` 缺 0004/0005 与未交付列 | ✅ 补 0004/0005 章节 + 「未交付列」表（`docker_version/containers/capacity/tags/components`） | `docs/schema_deviations.md` |
| N-04 | MINOR：§10.5 与代码事实不符 | ✅ 已更正：第 1 轮报告 §10.5 的 M-05/M-06 行标注「表述不成立」并指向本轮实现；第 1 轮修复日志 §9.4 加更正块；本文件 §11 记录真实状态 | `docs/code_review_report_backend_20261119_1.md` §10.5、`docs/repair_log_backend_20261119_1.md` §9.4 |
| N-05 | MINOR：`effective_artifact()` 无调用方 | ✅ 简处：发布端点调用它确认「本次发布确为生效版本」并写入审计（`effective_artifact_id/effective_version`），不再是死代码；到 Runtime 的投递链路仍属后续迭代 | `console/api/routes/resources.py`、`test_artifact_publish_gates_effective_version` |
| N-06 | MINOR：Hub 内存注册表重启影响未进部署文档 | ✅ `docs/deployment.md` §8.1 补「重启后 offline 抖动属预期 / unknown Operation 需人工 reconcile / Runtime 侧不受影响」 | `docs/deployment.md` |
| N-07 | MINOR：compose 未注入 `FA_MASTER_KEY` | ✅ compose 用 `${FA_MASTER_KEY:?...}` 强制注入 + `.env.example` 补主密钥与轮换变量 | `deploy/docker-compose.yml`、`.env.example` |
| N-08 | MINOR：列表端点 N+1 | ✅ `_nodes_payload` / `_runtimes_payload` 批量：Node 1 次查询、Runtime 固定 5 次聚合（分组/desired 版本/2×计数），与页大小无关；单对象路径复用批量实现保证一致性 | `console/api/routes/fleet.py`、`tests/test_console_api.py`、`tests/test_m08_m11_contract.py` 回归通过 |
| N-09 | MINOR：E2E 关闭噪声 + 测试卫生 | ✅ uvicorn 启动后补装关闭噪声过滤器（CancelledError 7 条 → 0 条）；移除 `tests/test_node_security.py` 模块级 `pytestmark`（3 条 PytestWarning 消失）；`TestRun.__test__ = False`（collection warning 消失） | `docs/evidence/e2e_story_r2.log`（`CancelledError` 计数 0）、`docs/evidence/pytest_full_r2.log`（仅 1 条第三方弃用警告） |
| N-10 | MINOR：效果账本无容量上限 | ✅ `MAX_EFFECT_ENTRIES`（默认 2000，可配）只淘汰终态条目，`started/unknown` 全保留（避免"效果未知"被误判为未执行） | `test_n10_effect_ledger_capacity_prunes_only_terminal` |
| MINOR-2 | ⚠️ 部分修（仍允许 previous > current） | ✅ `FA_MASTER_KEY_PREVIOUS_VERSION` 必须严格小于当前版本 | `test_minor_2_master_key_previous_must_be_lower` |
| MINOR-7 | ❌ drift/readiness 无 scope | ✅ `/config-drift` 按 `visible_runtime_ids` 裁剪并重算计数；`/runtimes/{id}/upgrade-readiness` 补 404 + `require_scoped` | `console/api/routes/governance.py` |
| MINOR-9 | ❌ README 过期 | ✅ 更正「本环境未安装 nanobot」（venv 为 0.4.1）与 M2 已完成事项 | `README.md` §已知限制 |
| MINOR-11 | ❌ `openapi_url` 三目冗余 | ✅ 生产环境 `openapi_url=None`（不再暴露 `/openapi.json`） | `console/main.py` |

### 11.2 回归（本轮亲自执行）

| 项 | 结果 | 证据 |
|---|---|---|
| 全量 pytest | **278 tests / 0 failed / 0 skipped**，EXIT=0（收尾轮复跑；`addopts=-q` 抑制摘要行，278 由 `[100%]` 进度点计数） | `docs/evidence/pytest_full_r2.log` |
| E2E `run_story` | **44/44 PASS**，`RESULT: PASS`，0 次 `database is locked`，0 条关闭噪声 | `docs/evidence/e2e_story_r2.log`、`tests/e2e/artifacts/e2e_story_evidence.json` |
| M-05/M-06 专项探针 | 原样复跑 `M-05=PASS`、`M-06=PASS` | `docs/evidence/m05_m06_evidence.json` |
| N-01 前后对照 | before 1862.888ms（×590）→ after 复跑 3.629ms（基线 3.294ms，×1.1） | `docs/evidence/n01_write_gate_hol_{before,after}.json` |
| `tests/test_groups_canary.py` flake | 复跑复现 `database is locked`（第 5 处写块漏改）→ 补 `begin_immediate` 后 **连续 10/10 通过** | 见 `docs/repair_log_backend_20261119_2.md` §5.2；commit `e2339ca` |

### 11.3 仍未处理（如实登记，不谎报）

第 1 轮遗留 MINOR 中，以下 6 项**本轮未修**（理由见 `docs/repair_log_backend_20261119_2.md` §6）：
MINOR-1（审计哈希链未落库锚定）、MINOR-3（登录限流进程内）、MINOR-4（`session_secret` 未参与会话签名）、
MINOR-5（bootstrap 口令强度）、MINOR-6（MCP discovery SSRF 面）、MINOR-8（`provider.base_url` 静默回退）。
另有 2 项能力延后：Console 重启后自动对账（现人工 `reconcile`）、Artifact 到 Runtime 的投递链路。
