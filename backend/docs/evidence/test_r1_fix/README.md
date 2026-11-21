# 阶段三测试 R1 后端缺陷修复取证（DEF-001/002/003/004/005/006）

- 修复分支：`main`（本地 commit，未 push）
- 修复前基线：`27b4fb6`（阶段三测试镜像 `6edca1ce` 的代码谱系；DEF-005/001/002/003/006/004 均未修）
- 修复后基线：见 `repair_log_backend_20261121_test_r1.md` 的 commit 表
- 取证方式：**同一份脚本**在「修复前 worktree（`git worktree add ... 27b4fb6`）」与「修复后工作树」各跑一次，
  输出 JSON + Console 日志，脚本位于 `scripts/probes/`。
- 环境：DB 放在本地盘（`/dev/shm`）避免 NFS fsync 干扰；SQLite 单库 + 真实 uvicorn/HTTP 并发。

## DEF-005（P0）12 并发写：写闸是否真的串行化

脚本：`scripts/probes/probe_def005_concurrency.py`（8 测试派发 + 2 Provider + 1 Secret + 1 配置 + 第 10s 10 并发 Provider，期间每 0.3s 探 `/ready`）

| 指标 | 修复前 27b4fb6 | 修复后（6c5b2ec） |
|---|---|---|
| 503 `DB_BUSY` | **30** | **0** |
| `database is locked` 日志 | **30**（`sql=BEGIN IMMEDIATE`） | **0** |
| 成功的测试派发 | 7 | **836** |
| Provider 创建/删除 | 1 / 1（4×503） | 104 / 104 |
| Secret 创建/删除 | 0（2×503） | 52 / 52 |
| 配置模板/版本/校验/发布 | 0（2×503） | 52 / 52 |
| 10 并发 Provider 突发 | 10×503 | 10×201 |
| `/ready` 非 200 | 0 | 0（p50 16.5ms / max 180ms） |
| 运行耗时 | 22.9s（大量请求被 6s 写闸预算耗尽） | 16.3s |

文件：`def005/def005_concurrency_before.json`、`def005/def005_concurrency_after.json`、
`def005/console_before.log`（含 30 条 `database is locked | sql=BEGIN IMMEDIATE`）、`def005/console_after.log`（0 条）。

## DEF-001（P1）+ DEF-002（P2）：回滚/effective/漂移必须用目标版本真实 body

脚本：`scripts/probes/probe_def003_def001.py` 场景 `def001`（发布 v1 → v2 → 坏 v4 → `rollback(v1)`）

| 字段 | 修复前 | 修复后 |
|---|---|---|
| `desired_version_id` | v1 | v1 |
| 版本快照 v1 body sha | `0b51acf0…91664` | `0b51acf0…91664` |
| `config:effective` sha | `68a68e28…0e8bd`（**v4 body**） | `0b51acf0…91664`（v1 body） |
| 生效 `max_model_calls` / provider model | 9 / `no-such-model`（v4） | **2 / `mock-small`（v1）** |
| `desired_manifest.version_id` / sha | v1 / v4 sha（指针与内容不一致） | v1 / v1 sha |
| `has_drift` | true | true（Runtime 仍跑 v4，符合预期） |

`0b51acf0…` 与 tester 报告 §8.2 记录的 v1 真实 body sha 一致。

文件：`def001_def003/before.json`、`def001_def003/after.json`。

## DEF-003（P1）：不可达 Provider 不得成为 last_good

同一脚本场景 `def003`（last_good=v1 → 发布坏 v4 → 设备上报 `last_good=v4`）

| 观测 | 修复前 | 修复后 |
|---|---|---|
| `promote_last_good` 返回 | v4（直接提升） | `None`（拒绝） |
| `last_good_version_id` | **v4（坏配置固化）** | **v1（保持上一良好）** |
| `last_error_code` | null | `LAST_GOOD_PROBE_FAILED` |

修复后 Console 日志：`拒绝提升 last_good: ... Provider 健康探测失败: 探测 http://127.0.0.1:9/v1/models 失败: ConnectError: Connection refused`。
可达性正向用例由 `tests/test_def003_last_good_probe.py` 用真实本地 HTTP `/v1/models` 200 覆盖。

## DEF-006（P2）：控制消息落库失败后及时终态 + in_flight 清理

脚本：`scripts/probes/probe_def006_def004.py` 场景 `def006`（L1 timeout=10s 的 run 已 running，距创建 25s，结果始终未落库，触发一次控制面清扫）

| 观测 | 修复前 | 修复后 |
|---|---|---|
| 清扫后状态 | **running**（阈值 2×10+10=30s） | **timed_out**（阈值 10+10=20s） |
| `metrics.stage` | running | timed_out |
| `in_flight_tasks` | 1（空闲仍挂在途） | **0** |

另：ACK 落库失败时登记 `_pending_test_failures`，下一次 tick 重试终态（单测
`test_ack_persist_failure_is_retried_to_terminal`）。

## DEF-004（P3）：succeeded 后 metrics.stage 终态同步

同一脚本场景 `def004`：

| 观测 | 修复前 | 修复后 |
|---|---|---|
| `status` | succeeded | succeeded |
| `metrics.stage` | **running** | **succeeded** |

文件：`def006_def004/before.json`、`def006_def004/after.json`。
