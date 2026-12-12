# 交付前清账批（后端）· 2026-11-21

- 任务：kanban `t_c0cdbcd4`（backend_dev）
- 仓库：`backend/flash-agent-backend`，起点 `72edabd`，本批提交（未 push）：
  - `cd2fdd7` fix(cleanup)：本轮全部代码/测试/契约/文档/证据
- 范围：**严格按任务书清单**（R2 新发现 3 项 + 企微复审 r2 的 MINOR-09/10 + 反馈 round2 MINOR-11 + DEF-012 快审 5 MINOR/3 INFO）。
  清单外的历史 INFO 明确列为「未处理」并写理由（§7），不夹带。

---

## 0. 结论速览

| ID | 级别 | 结论 | 证据 |
|---|---|---|---|
| DEF-006R | P2 | ✅ 修复（匹配 + 参数落定 + 覆盖态终态），探针 before/after 对照 | §1、`docs/evidence/cleanup_20261121/probe_def006r_*.json` |
| INFO-04 | P3 | ✅ 契约改必填（行为不放宽，故选择「契约必填」而不是放宽实现） | §2 |
| INFO-05 | P3 | ✅ 根因查明并修复（`Depends(scope="function")`），压测窗口前置复现 404 | §3、`pre_fix_info05_minor09_fail.log` |
| MINOR-09 | MINOR | ✅ `BEGIN IMMEDIATE` 收敛校验+插入，放大窗口下修复前 8/8 越限 | §4、`minor09_after.log` |
| MINOR-10 | MINOR | ✅ 引用与键数口径改正（文档/注释） | §5 |
| MINOR-11 | MINOR | ✅ OpenAPI 96 处 422 → 400、`ErrorEnvelope`，契约重导出（仍 79 paths） | §6 |
| DEF-012 MINOR-01..05 / INFO-01..03 | — | ✅ 8/8 逐条处理 | §7 |

---

## 1. DEF-006R（P2）`config_rollback` 操作永不终态

### 1.1 根因（复现 R2 现场形状）

`operation_service.config_operation_for()` 只比对 `request_params['config_version_id']`；
而 `POST /runtimes/{id}/config:rollback` 创建操作时写入的参数是
`{"target_version_id": <目标>, "reason": ...}`（回滚到 last_good 时目标还是 `null`）。
于是：

1. Runtime 上报 `CONFIG_APPLIED(version_id=target)` → `finish_config_operation()` 按版本号
   找不到这条操作 → 操作停在 `accepted/config_pending`；
2. 对账扫描 `_sweep_stale_operations` 虽认 `target_version_id`，但只在「`applied == 目标`」
   时收口；R2 场景里紧接着又发布了坏版本/恢复基线，`desired` 早就变了 → 只能
   `mark_unknown`，而 `unknown` **也是非终态**，同样计入 `in_flight_tasks`；
3. 结果：`in_flight_tasks` 永久 ≥2（R2 观测 2 条 rollback + 1 条 R1 遗留 unknown），
   「重启/升级前 in_flight 必须为 0」的门禁永远不满足。

### 1.2 修复（三处，缺一不可）

| 位置 | 改动 |
|---|---|
| `console/services/operation_service.py` | `operation_version_ids()` 同时认 `config_version_id` / `target_version_id`；`config_operation_for()` 用集合匹配（兼容存量只有 `target_version_id` 的数据）。新增 `update_request_params()` 用于「事后才能确定」的目标写回。`unknown` 增加 `timed_out` 出边。 |
| `console/api/routes/config_m2.py` | `rollback_runtime()` 解析出真实目标后，把 `config_version_id` + `target_version_id` **一起写回**操作参数 —— 操作参数与实际指针从此一致。 |
| `console/control/plane.py` | 对账扫描新增「目标已被后续版本覆盖」分支：`desired ∉ 操作目标` 时以**终态** `timed_out`（`error_code=SUPERSEDED`）收敛；`unknown` 状态的历史卡单同样处理。 |

> 语义说明：被覆盖的操作其成败**永远无法再确认**，此前只能 `unknown`(非终态) →
> `reconcile_required`(仍非终态)。改成 `timed_out` 是让它成为「无确认结果」的终态，
> 既不再污染 `in_flight`，也保留了 `error_code/error_message` 说明「不是设备失败」。

### 1.3 before/after 探针（同一脚本、同一代码路径）

探针：`docs/evidence/cleanup_20261121/probe_def006r_rollback.py`
（发布 v1→应用→发布 v2→应用→创建 rollback 操作→`rollback_runtime`→accepted→
`handlers._handle_config_applied` 上报，与线上同一条处理链）。

| 版本 | 操作状态 | finished_at | in_flight 上报前/后 | verdict |
|---|---|---|---|---|
| 修复前 `72edabd`（`git worktree` 独立检出运行） | `accepted / config_pending` | `null` | 1 / **1** | **STUCK** |
| 修复后 `cd2fdd7` | `succeeded / applied` | 有值 | 1 / **0** | **PASS** |

原始输出：`probe_def006r_before.json`、`probe_def006r_after.json`。

### 1.4 回归用例（`tests/test_def006r_rollback_operation.py`，4 例）

1. 显式目标回滚 → 上报后 `succeeded` + `finished_at` + `in_flight=0`；
2. 回滚到 last_good（请求不传目标）→ 操作参数落定为真实目标（两个键都写）→ 同样终态；
3. 存量数据只有 `target_version_id` 也能匹配、不同版本不误匹配；
4. 目标被覆盖的卡死操作 → 对账扫描收敛为 `timed_out/SUPERSEDED`，`in_flight=0`。

---

## 2. INFO-04 `config:rollback` 幂等键：契约改为必填（行为不放宽）

**选择：契约改成必填**，理由：幂等键在本仓是「重放安全」的唯一手段（`(requested_by,
idempotency_key)` 唯一 + 重放返回既有 Job），放宽成可选会让「网络重试 → 重复回滚/重复发布」
重新变成可能，风险高于文档一致性成本。

实现：`console/api/openapi_contract.py` 在生成 OpenAPI 后把**实机强制**幂等键的 operation
的 `Idempotency-Key` 标为 `required: true`、`schema.minLength=1`。核对时发现不止 rollback：
`config:apply`、`runtime-groups/{id}/publish`、`runtime-groups/{id}/canary` 同样强制
（缺键 400 `IDEMPOTENCY_KEY_REQUIRED`），一并标必填（4 个 operation）。

行为不变：缺键仍是 400 `IDEMPOTENCY_KEY_REQUIRED`（不是 FastAPI 的 422/400 校验错误形状）。

---

## 3. INFO-05 压测下 `GET /tests/{id}` 即建即 404（3/983）

### 3.1 根因（读的不是"没提交"，而是"提交还没发生"）

`console/api/deps.py::get_db` 是 FastAPI 的 **yield 依赖**，且用的是默认
`scope="request"`：FastAPI **先把响应发给客户端**，之后才执行 `yield` 之后的 `db.commit()`。
本仓写请求还要排写闸（单写者 + busy 重试），压测时「响应已发」到「真正 commit」之间的
窗口被拉长到几十毫秒 —— 客户端拿到 202 立刻读详情就会 `TEST_RUN_NOT_FOUND`。
（不是事务可见性问题：WAL 下新事务读的是最新已提交快照；也不是写闸丢行。）

### 3.2 修复

```python
DbSession = Annotated[Session, Depends(get_db, scope="function")]
```

`scope="function"` 让 post-yield 代码在**响应发出之前**执行：commit 完成才回响应；
提交失败也会走异常处理返回 5xx，而不是"已回 201、库里没有"。

### 3.3 证据（真实 uvicorn + 人为放慢 commit，TestClient 测不出顺序）

`tests/test_info05_read_after_write.py`：把 `commit` 放慢 1s，用真实 uvicorn 跑应用，
POST 202 后立刻 GET 详情 + 独立 `sqlite3` 连接核对。

| 版本 | 结果 |
|---|---|
| 修复前 `72edabd` | **FAIL**：`POST 已返回 202 但详情 404 … TEST_RUN_NOT_FOUND`（与 R2 现象一致）；结构断言 `scope` 也失败 |
| 修复后 `cd2fdd7` | **PASS**：detail 200 + 独立连接能查到该行 |

原始日志：`pre_fix_info05_minor09_fail.log`（前两条 FAILED 即本项）。

附带影响：所有写端点（不只测试中心）都获得了「响应即已提交」语义；这也是 /tests 之外的
同类窗口（例如创建 Provider 后立刻读）一并消除的原因。

---

## 4. MINOR-09 通道上限 / bot_id 校验的 count-then-insert 并发窗口

- 位置：`console/services/resource_service.py::create_channel` / `update_channel`
- 修复：**在任何读之前** `begin_immediate(db)`（跨进程也只有单写者；已在写事务内时幂等
  no-op），使「COUNT 上限校验 + bot_id 唯一性校验 + INSERT」落在同一个写事务。
- 不用唯一索引兜底的原因：`bot_id` 存在 `settings_json` 里，加唯一约束需要表达式索引 +
  新迁移（user_version 7），影响面大于收益；事务内校验已覆盖同一故障模式，且与既有
  「写闸/单写者」模型一致。

回归（`tests/test_minor09_channel_atomic.py`，人为放大窗口 150ms 模拟复审手法）：

| 场景 | 修复前 `72edabd` | 修复后 `cd2fdd7` |
|---|---|---|
| 15 条已满 + 8 线程并发创建 | **8/8 全部 created**（越限） | **恰好 1 个 created**，其余 `CHANNEL_LIMIT_EXCEEDED`，总数 = 16 |
| 4 线程同一 `bot_id` | **4/4 全部 created**（重复 bot_id） | **恰好 1 个 created**，其余 `CHANNEL_BOT_CONFLICT` |

---

## 5. MINOR-10 协议引用与键数口径

- `runtime/channels/wecom_protocol.py` 头注释、`tests/test_wecom_protocol.py` 头注释、
  `docs/deployment/07_config_secrets.md §4.3`：把"官方 Python SDK `wecom-aibot-sdk-python` 0.1.7"
  改为**企业微信官方组织 `WecomTeam/wecom-aibot-python-sdk` 1.0.1**（Node 官方
  `@wecom/aibot-node-sdk` 1.0.6），并注明 0.1.7 是第三方移植包。
- `docs/repair_log_backend_20261121_wecom_major.md §5.3`：wecom 键数口径改为
  **15 键 = 13 个有效键 + 2 个 deprecated（app_id/agent_id）**，前端按 13 个有效键开发。

---

## 6. MINOR-11 OpenAPI 422 vs 实机 400 VALIDATION_ERROR

- 根因：FastAPI 给每个 operation 自动声明 `422 Validation Error`，但本仓
  `console/api/errors.py` 把 `RequestValidationError` 统一映射成 **400 `VALIDATION_ERROR`**
  （统一错误封套）。契约与实机不一致，前端只能按实机镜像（其 mock 早已按 400 做）。
- 修复：`console/api/openapi_contract.py`（`install_openapi_alignment`）在生成契约后
  确定性重写：`422` → `400`（描述写明实机口径，schema 指向新增
  `components.schemas.ErrorEnvelope`），并移除不再被引用的
  `HTTPValidationError` / `ValidationError` 组件。**不改任何路由签名/运行时行为**。
- 契约变动：`docs/contracts/openapi.json`（仓库副本 + 项目级副本）重导出，
  **paths 仍为 79**；`"422"` 出现次数 96 → **0**，`"400"` 96。
- 回归：`tests/test_minor11_openapi_alignment.py`（4 例）+ `test_openapi_contract_sync`
  两份契约逐字节比对通过；并断言实机非法请求体 → 400 `VALIDATION_ERROR`。
- **前端影响**：类型生成会把 422 分支换成 400；前端 mock/错误处理已按 400 实现（MINOR-11
  即由 FE 对齐发现），无需前端改代码，但下次生成类型时会看到该 diff。

---

## 7. DEF-012 快审：5 MINOR + 3 INFO

| ID | 处理 |
|---|---|
| MINOR-01 「`--help` 用例无区分力」 | `tests/test_script_entrypoints.py` 改为**真实执行路径**：迁移真跑、`export_openapi.py` 真导出（断言产物含 `"paths"`）、`backup_restore_drill.py` 真演练（断言 `passed: true`）；另加**AST 不变式**用例 `test_all_scripts_insert_repo_root_before_project_imports`，按行号判定 `sys.path.insert` 先于 `console/shared/runtime/node/mocks` 导入，覆盖 `scripts/` 全目录 15 个脚本。 |
| MINOR-02 明文口令字面量 | 测试改用 `secrets.token_urlsafe` 生成一次性口令；`scripts/backup_restore_drill.py` 改为 `FA_DRILL_ADMIN_PASSWORD` 或随机值；`08_operations.md` 的 docker 示例口令改为 `$FA_BOOTSTRAP_ADMIN_PASSWORD`。（历史 `docs/evidence/*` 探针脚本里的本地口令不属产品代码，未动。） |
| MINOR-03 非本地盘环境静默 skip | `_local_temp_dir()` 支持 `FA_DEF012_TMPDIR` 指定已知本地盘，候选 `/tmp`、`var/tmp`；`FA_DEF012_REQUIRE_TESTS=1` 时**失败而不是 skip**；skip 原因列出探测过的目录。 |
| MINOR-04 迁移链/表数文档陈旧 | `docs/deployment.md` 迁移链补到 `0006_channel_runtime_scope`、表数 27→**28**（§9 验收项同步）；`docs/deployment/README.md` 迁移链补 0006；`console/api/routes/health.py::EXPECTED_TABLES` 27→**28**（仍是下界判断 `len < EXPECTED_TABLES`，不会误报旧库）。 |
| MINOR-05 `cfg.cmd_opts` 事后覆盖 | 改为 `Config(str(alembic_ini), cmd_opts=argparse.Namespace(x=[f"db_url=..."]))` 官方构造参数，不再写私有属性、也不会丢调用方 `-x`。 |
| INFO-01 entrypoint 依赖 cwd | `deploy/entrypoint-console.sh` 开头 `APP_DIR=$(cd -- "$(dirname -- "$0")/.." \&\& pwd); cd "$APP_DIR"`，`python -m console.db.fsguard` 不再依赖 `docker run -w`。`sh -n` 语法检查通过。 |
| INFO-02 容器 digest ↔ commit 不可考 | `/ready` 新增 `build_revision`（来自 `FA_BUILD_REVISION`），deployment §9 增加注入与对账步骤。 |
| INFO-03 `-q` 双写导致摘要缺失 | deployment §9 增加取证命令口径：`.venv/bin/python -m pytest -o addopts="" --junitxml=...`（本批全量回归即用该口径）。 |

DEF-012 回归复跑：`tests/test_script_entrypoints.py` **8 passed**（含真实演练），
日志 `docs/evidence/cleanup_20261121/def012_entrypoints.log`。

---

## 8. 全量回归（本机亲跑，一次）

命令（输出重定向后读摘要，避免 `-qq` 吞掉摘要行）：

```
.venv/bin/python -m pytest -o addopts="" -q --junitxml=…/junit_cleanup.xml
```

按上述命令亲跑一次（2026-11-21 13:20 UTC 后，HEAD=cd2fdd7）：

- **577 passed, 1 skipped, 0 failed**（`393.78s`；junit 汇总 `tests=578 / failures=0 / errors=0 / skipped=1`，`FAILED CASES: none`）
- 日志：`docs/evidence/cleanup_be/pytest_full_final.log`

DEF-006R after 探针（HEAD 重建库直跑，回滚终态 + in_flight 归零）：
`docs/evidence/cleanup_20261121/probe_def006r_after_head.log` 与
`docs/evidence/cleanup_be/probe_def006r_after_rerun.json` —— 两条均
`status=succeeded / phase=applied / in_flight_before=1 → after=0 / verdict=PASS`，
before 对照见 `probe_def006r_before.json`（`probe_def006r_rollback.py` 可复跑）。

---

## 9. 未处理 / 说明（不在本批清单）

| 项 | 原因 |
|---|---|
| 企微复审 r2 新 INFO-05（订阅鉴权失败无限退避，官方 5 次上限） | 属**行为变更**（需引入「鉴权失败→通道终态」状态机），不在清账清单；建议下一轮健壮性批次处理。 |
| 企微复审 r2 新 INFO-06（ack 缺 `errcode` 视为成功） | 真实网关必带 `errcode`，风险低；改为 fail-closed 会与 mock/握手实现耦合，留待下轮。 |
| ENV-02（P1，Runtime 未注入 `FA_WECOM_BOT_SECRET`） | **部署前置**，需人类在部署环境注入后重建 runtime 容器；非代码缺陷（fail-closed 行为正确）。 |
| ENV-03（`secret/README-testing.md` 版本/企微状态过期） | 属项目根 `secret/` 目录的测试说明，不在本仓代码清单；建议 lead 顺手改。 |
| 配置草稿 v12~v55（约 44 条压测残留，无删除端点） | 部署数据清理，非代码；重建部署环境时自然消失。 |
