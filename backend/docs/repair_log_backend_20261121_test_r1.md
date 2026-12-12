# 后端修复日志 —— 阶段三测试 R1 核心缺陷（P0 写闸 + 回滚 + last_good 等 6 项）

- 日期：2026-11-21
- 依据：`docs/test_report_r1.md`（§2/§3 复现步骤、§8.1 缺陷明细）与 `docs/evidence/test_r1/`
- 工作目录：`backend/flash-agent-backend`
- 分支：`main`（本地 commit，**未 push**）
- 修复前基线：`27b4fb6`（测试镜像 `6edca1ce` 的代码谱系）
- 范围：仅 DEF-005 / DEF-001+002 / DEF-003 / DEF-006 / DEF-004；未改前端、未改企微（DEF-007~010 不在本轮）、未 push
- 取证：`docs/evidence/test_r1_fix/`（README 为总表，脚本在 `scripts/probes/`，同一脚本修复前后各跑一次）

---

## 1. 结论速览

| 缺陷 | 级别 | 状态 | 关键证据（修复前 → 修复后） |
|---|---|---|---|
| DEF-005 写闸并发失效 | **P0** | ✅ 修复 | 12 并发写：503 DB_BUSY 30 → **0**；`database is locked` 30 → **0**；成功派发 7 → **836** |
| DEF-001 回滚内容不一致 | P1 | ✅ 修复 | rollback(v1) 后 `effective` sha `68a68e28…`（v4）→ **`0b51acf0…`（v1）**；max_model_calls 9 → **2** |
| DEF-002 effective/漂移同源 | P2 | ✅ 修复 | 同上；`desired_manifest` 指针=内容=v1；回滚后 `has_drift=true`（Runtime 仍跑 v4） |
| DEF-003 坏配置固化 | P1 | ✅ 修复 | 不可达 v4 上报：last_good v4 → **保持 v1** + `LAST_GOOD_PROBE_FAILED` |
| DEF-006 test run 僵尸 | P2 | ✅ 修复 | 25s 时仍 running/in_flight=1 → **timed_out / in_flight=0**；ACK 落库失败下一 tick 终态 |
| DEF-004 metrics.stage 不同步 | P3 | ✅ 修复 | succeeded 后 stage `running` → **`succeeded`** |

回归：全量 pytest、E2E、DEF-005 专项见 §7。

---

## 2. DEF-005（P0）：写闸并发失效

### 2.1 根因

上一轮加固已把「写闸释放时机」修到 SQLite 写事务生命周期（`6c5b2ec`：`after_transaction_end`
里只有当 `session.in_transaction()` 为假才释放，否则推迟到 commit/rollback）。本轮复核确认：

1. **闸内泄漏**：旧实现每次 `Session.flush()` 都会触发 `after_transaction_end`（SQLAlchemy
   子事务），把闸提前放掉，而 SQLite 写事务要到 `commit()` 才结束 → 其它线程拿到闸后
   `BEGIN IMMEDIATE` 被仍持锁的连接挡住。
2. **驱动层忙等过短**：`busy_timeout` 只有 250ms（测试报告 `/ready` 观测一致），且
   pysqlite 忙等不释放 GIL，长忙等会拖住整个进程，所以它只能当**后备**，不能当主防线。
3. 写闸覆盖了所有 `GatedSession` 写路径（HTTP 写事务、心跳、控制面 tick、ACK 落库），
   闸外只剩只读连接；本轮用并发探针实测复核，无绕过路径。

### 2.2 修复

- `console/db/base.py`：`_release_write_gate()` 只在根事务结束时释放（已由 `6c5b2ec` 落地，
  本轮用探针回归确认）；`sqlite_busy_timeout_ms()` = `max(DRIVER_BUSY_TIMEOUT_MS,
  min(写闸预算, 500))`，即**驱动忙等 ≤ 500ms 且 ≤ 写闸预算**（默认 6000ms 预算下取 500ms，
  预算被调小到 250ms 以下时仍保 250ms 下限），作为后备而非主防线；注释/文档同步删掉
  历史遗留的 `busy_timeout=5000` 口径（`f06633b`）。
- 探针脚本 `scripts/probes/probe_def005_concurrency.py`：8 测试派发 + 2 Provider + 1 Secret
  + 1 配置 + 第 10s 10 并发 Provider，期间 0.3s 探 `/ready`；DB 放本地盘排除 NFS fsync 干扰。
- **回归中发现的断言不一致（已修，不改回契约）**：`tests/test_db_schema.py` 原先断言
  `busy_timeout == DRIVER_BUSY_TIMEOUT_MS`（250），与本轮新契约（默认 500）冲突，全量回归
  暴露 1 条失败；改为断言「连接 PRAGMA == 策略函数值」+ `250 ≤ busy ≤ 500` + `busy ≤ 写闸预算`，
  把契约收得更紧而不是放宽（`f06633b`）。

### 2.3 前后对照（`docs/evidence/test_r1_fix/def005/`）

| 指标 | before `27b4fb6` | after `6c5b2ec` |
|---|---|---|
| 503 `DB_BUSY` | 30 | **0** |
| `database is locked`（`sql=BEGIN IMMEDIATE`） | 30 | **0** |
| 测试派发成功 | 7 | **836** |
| Provider / Secret / 配置写 | 1·1 / 0 / 0（大量 503） | 104·104 / 52·52 / 52·52 |
| 10 并发 Provider 突发 | 10×503 | 10×201 |
| `/ready` | 200（0 非 200） | 200，p50 16.5ms / max 180ms |

> 说明：测试报告观测的 74×503 / 111×locked 是 10s 内、NFS 工作区 + 真实容器链路的数字；
> 本轮在本地盘用同一并发形态复现出同签名失败（`database is locked | sql=BEGIN IMMEDIATE`），
> 并验证修复后归零。

**修复后复跑（本轮收尾，最终代码树 `f06633b`）**：`def005_concurrency_final.json` /
`def005_concurrency_reverify.json` / `console_reverify.log` —— 503 `DB_BUSY` **0**、
`database is locked` **0**、5xx **0**、`/ready` 44 次采样全 200（p50 16ms / max 182ms）；
14.1s 内完成 718 次测试派发（全 202）、90 Provider 建/删、45 Secret 建/删、46 配置建/发布、
10 并发 Provider 突发（全 201）。

---

## 3. DEF-001（P1）+ DEF-002（P2）：回滚/effective/漂移以目标版本真实 body 为准

### 3.1 根因

`config_service.runtime_layers()` / `effective_config()` 一律取「每个模板的最新已发布版本」，
回滚只改指针不改内容源 → 指针=v1、下发内容=v4；`desired_manifest.sha256`、
`reconcile_view.evaluated_sha256`、`drift_service` 全部继承同一错误源，`reconcile` 报 in_sync。

### 3.2 修复（`f9a2116`）

- `runtime_layers(db, runtime_id, source="desired"|"applied")`：以 Runtime 的
  desired/applied **指针版本**为锚（锚版本用其真实 body），其余层仍取最新已发布；
  指针指向的模板不在命中范围时显式补层（不静默丢弃指针）。
- `config:effective` / `desired_manifest` / `reconcile_view` / drift 计算分别使用
  desired / applied 源，不再共用「最新已发布」。

### 3.3 前后对照（`docs/evidence/test_r1_fix/def001_def003/`）

| 观测（rollback 到 v1 后） | before | after |
|---|---|---|
| `effective` sha | `68a68e28…0e8bd`（v4 body） | **`0b51acf0…91664`（v1 body，与版本快照一致）** |
| `max_model_calls` / provider model | 9 / `no-such-model` | **2 / `mock-small`** |
| `desired_manifest.version_id` | v1 | v1 |
| `desired_manifest.sha256` | v4 sha（指针≠内容） | **v1 sha** |
| `has_drift` | true | true（Runtime 仍跑 v4，符合「回滚后尚未应用」） |

---

## 4. DEF-003（P1）：last_good 提升前主动探测

### 4.1 根因

last_good 完全信任设备侧「应用成功后 5s 观察窗」——观察窗只证明进程没崩，
`http://127.0.0.1:9/v1` 这类不可达 Provider 也会被申报为 last_good，坏配置被固化成回滚基线。

### 4.2 修复（`f62ee28`）

- 新增 `console/services/provider_health.py`：`GET {base_url}/models` 主动探测；
  连接错误/超时/5xx = 不可用，401/403/2xx/3xx/4xx = 可达；TTL 60s 缓存，超时默认 1500ms
  （`FA_LAST_GOOD_PROBE_TIMEOUT_MS`），`probe_enabled()` 支持 `FA_LAST_GOOD_PROBE=0` 显式关闭。
- `config_service.promote_last_good()`：推进前按**目标版本真实 body**（`config_for_version`，
  复用指针锚定的 `runtime_layers`）解析 Provider 并探测；失败则**不提升**、保持上一 last_good、
  置 `assignment.last_error_code=LAST_GOOD_PROBE_FAILED` 并 WARNING；成功后清除该告警码。
- 指针未变化时不重复探测（心跳每次上报 last_good，探测只在变更时发生）。
- 单测：`tests/test_def003_last_good_probe.py`（真实本地 HTTP 端点：可达 → 提升、不可达 → 拒绝、
  环境开关、目标版本 vs 最新已发布）。E2E 在 harness 显式关闭探测（无真实 Provider 端点）。

### 4.3 前后对照

| 观测 | before | after |
|---|---|---|
| `promote_last_good` 返回 | v4 | `None` |
| `last_good_version_id` | **v4（坏）** | **v1（保持）** |
| `last_error_code` | null | `LAST_GOOD_PROBE_FAILED` |

---

## 5. DEF-006（P2）：test run 及时终态 + in_flight 计数清理

### 5.1 根因

- 兜底阈值 `created_at + 2×timeout + 10`（L1=30s），控制消息/ACK 落库失败后 run 长时间 running。
- `_apply_ack` 落库异常被吞掉，没有任何终态补偿；`in_flight_tasks` 统计非终态 run → 空闲仍为 1。

### 5.2 修复（`e7b6b08`）

- `test_service.sweep_expired()`：`created_at + timeout_seconds + STALE_GRACE_SECONDS(10)`，
  覆盖 `queued` 与 `running`；控制面 tick 调用（替代旧的 2×+10 循环）。
- `_pending_test_failures`：ACK/失败结果落库失败时登记，下一次 tick 重试写终态（日志可观测）。
- `test_service.mark_failed()` + `_finish()`：统一 status / `metrics.stage` / result / finished_at。

### 5.3 前后对照

| 观测（L1，25s） | before | after |
|---|---|---|
| 清扫后状态 | **running** | **timed_out** |
| `in_flight_tasks` | 1 | **0** |

---

## 6. DEF-004（P3）：metrics.stage 终态同步

`apply_result` / `mark_timeout` / `mark_failed` 统一写 `metrics["stage"]=终态`；ACK 拒绝路径改走
`mark_failed`。前后对照：succeeded 后 stage `running` → **`succeeded`**。

---

## 7. 回归与自测

| 项 | 结果 |
|---|---|
| 全量 pytest | **492 passed, 1 skipped, 0 failed**（493 collected，EXIT=0，313.8s；`--junitxml` 计数） |
| E2E（`tests/e2e/run_story.py`） | **44 [PASS] / 0 [FAIL] / RESULT: PASS / EXIT=0** |
| DEF-005 并发专项 | **修复后复跑 503=0 / locked=0 / `/ready` 44/44 200**（before/after 见 §2.3） |
| 缺陷专项单测 | `tests/test_def005_writegate_lifetime.py`、`test_def001_rollback_body.py`、`test_def003_last_good_probe.py`、`test_def006_004_test_terminal.py` **18 passed**；`test_db_schema.py`+`test_console_api.py` 契约相关 **30 passed** |

---

## 8. 纪律声明

- 仅改后端；未 push；未改前端/企微/部署编排。
- 每批立即 commit；证据为真实执行输出（同一脚本修复前后对照，日志/JSON 落盘）。
- 全量回归**真实执行**并有失败记录：首轮 1 failed（`test_pragmas_are_enforced_on_every_connection`，
  新契约 500 vs 旧断言 250），定位为本轮契约变更的连带影响，修断言而非回滚修复，复跑 0 failed。
- 临时资源：修复前 worktree `/tmp/fa-def005-before` 用后移除；探针 DB 在 `/dev/shm`（tmpfs），
  目录随用随删；未新建/未遗留容器（`docker ps -a | grep fa-` 为空）。

## 9. commit 列表（本地，未 push）

| sha | 说明 |
|---|---|
| `6c5b2ec` | fix(write-gate): 写闸持有区间=SQLite 写事务生命周期（DEF-005 P0） |
| `f9a2116` | fix(config): 回滚/effective/漂移以指针版本真实 body 为准（DEF-001 P1 / DEF-002 P2） |
| `f62ee28` | fix(config): last_good 提升前主动探测 Provider 可达性（DEF-003 P1） |
| `e7b6b08` | fix(test-center): 及时终态+in_flight 清理（DEF-006 P2）与 metrics.stage 终态同步（DEF-004 P3） |
| `20fdb6f` | docs(evidence): 测试R1 六项缺陷修复前/后对照取证 + 可复跑探针 |
| `f06633b` | fix(write-gate): busy_timeout 后备策略文档化并对齐回归断言（DEF-005），含 DEF-005 修复后复跑证据 |
| 本文档提交 | docs(repair-log): 本日志 + 全量回归/E2E/并发专项结果（见 `git log -1`） |
