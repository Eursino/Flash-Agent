# 后端第 3 轮审查通过后遗留 MINOR 清理修复日志（N-11 / N-12 / N-13）

- 任务：kanban `t_eadacf67`「[清理] FlashAgent 后端 - 审查后遗留 MINOR 快修（N-11/12/13）」
- 输入：`docs/code_review_report_backend_20261119_3.md`（第 3 轮审查，**approved=true**，已推送 GitLab）
- 范围：**严格限定报告 §7 的 N-11 / N-12 / N-13 三项**，未扩大；未改前端、未改 upstream
- 纪律：全部改动只在本地 `main` commit，**未 push**（由 lead 统一推送）
- 执行方：backend_dev（唯一 worker，串行；上轮因环境所有权冲突崩溃，本轮按 lead 恢复指令继续）

本轮定位为「审查通过后的非阻塞快修」，按工作流免完整审查轮，但每一项都保留可复跑证据。

---

## 1. N-11 健康观察窗口缺显式健康信号 —— 已接线

### 1.1 审查指出的三条事实（清理前）

| 事实（报告 §7 N-11） | 清理前状态 |
|---|---|
| 全仓 `grep -rn "mark_unhealthy"` 非测试命中 0 | 属实：只有 `tests/` 调用 |
| `pending_good_ready()` 仅测试引用 | 属实：窗口推进靠 `_confirm_health_after_window` 里 `await asyncio.sleep(window)`，与落盘 `pending_good_deadline` 无关联 |
| 心跳 `components` 异常只把 Runtime 置 `degraded`，不参与 last_good 决策 | 属实：`record_heartbeat` 置 `degraded` 后仍无条件 `promote_last_good` |

由此产生三个后果（报告原文）：①「应用成功但运行异常」的版本窗口到期后仍会成为 `last_good`；
②组件级异常不参与 last_good 决策；③Runtime 在窗口内重启后 `pending_good_*` 无人复核。

### 1.2 修复（4 处生产接线，最小改动）

| # | 位置 | 改动 |
|---|---|---|
| 1 | `runtime/config_store.py` | 新增 `note_execution_result(success=...)`：连续失败达 `FA_CONFIG_HEALTH_FAILURE_THRESHOLD`（默认 **3**，`<=0` 关闭该信号）即 `mark_unhealthy(error_code="RUNNER_EXECUTION_FAILURES")`（`effective_config` 立即回退 `last_good`、清 `pending_good_*`）；成功一次清零；重复触发幂等返回 `None`。新增可观测属性 `execution_failure_streak`、`health_failure_threshold`，并暴露在 `config_summary()`；`apply_config()` 重置计数（换版本不串味）。环境变量用 `_int_env()` 解析，非法值回落默认值（配置错误不阻断启动） |
| 2 | `runtime/service.py`（`POST /v1/execute`） | 执行结果 `result.succeeded` 与**异常分支**（provider 不可达/鉴权失败等）都交给 `note_execution_result()`；触发异常时记 `warning`（含版本、连续次数、错误码） |
| 3 | `runtime/control_client.py` | ①`_confirm_health_after_window()` 改为轮询 `pending_good_ready()`（以落盘 deadline 为准），而不是无条件睡满窗口；②新增 `_resume_pending_health()`，在 welcome 收敛 `desired` 之后执行：已到期立即 `confirm_healthy`，未到期按剩余窗口继续等待，已判异常则保持 `last_good`；③`_components()` 在 `unhealthy_version_id == applied_version_id` 时上报 `runner="unhealthy"`（HELLO 与心跳共用，去掉重复实现） |
| 4 | `console/services/runtime_service.py`（`record_heartbeat`） | 组件值命中 `error/unhealthy/failed` ⇒ 置 `degraded`，且**拒绝**把与当前 `applied_version_id` 相同的版本推进为 `last_good`（记 `warning`）；组件恢复后同一条心跳可正常推进 |

### 1.3 修复后的语义（与需求 §7.2 / M-06 的关系）

- `last_good` 仍是「设备健康证据驱动 + Console 校验落库」的双指针；本轮不改变 M-06 的核心要求，只补足「健康输入」。
- 「应用成功但运行异常」的版本：连续失败达阈值 ⇒ `unhealthy_version_id` 置位 ⇒ 本地 `effective_config` 回退 `last_good`、窗口不再推进；Console 侧 `applied` 保留实况、`last_good` 停在上一个良好版本，回滚目标正确。
- 组件异常：Runtime 置 `degraded`（不是 `offline`），`last_good` 不推进；异常恢复即可推进，无需人工介入。
- 窗口内重启/重连：`pending_good_deadline` 已落盘，`_resume_pending_health()` 复核后按事实推进或保持。

### 1.4 用例（`tests/test_n11_health_wiring.py`，10 个）

| 用例 | 覆盖点 |
|---|---|
| `test_n11_consecutive_failures_mark_unhealthy_and_fall_back` | 未达阈值不标记；达阈值标记 + 回退 + 清 pending；重复触发幂等 |
| `test_n11_success_resets_streak_and_apply_resets_counter` | 成功清零；`apply_config` 重置；阈值 0 关闭信号 |
| `test_n11_window_promotes_healthy_version` | 窗口到期由 `pending_good_ready()` 判定并推进 |
| `test_n11_window_skips_unhealthy_version` | **「应用成功但组件异常 ⇒ 窗口后 last_good 不推进」**（报告建议的用例），且 `effective_config` 已回退 |
| `test_n11_resume_after_window_expired_promotes` | 窗口内重启（内存定时任务丢失）后重连立即复核推进 |
| `test_n11_resume_before_deadline_waits_then_promotes` | 未到期继续等待，到期后推进 |
| `test_n11_resume_does_not_promote_unhealthy_pending` | 已判异常的 pending 版本重启后也不推进 |
| `test_n11_components_report_runner_unhealthy` | 心跳/HELLO 组件口径上报 `runner=unhealthy` |
| `test_n11_heartbeat_component_error_blocks_last_good_promotion` | Console `record_heartbeat` 组件异常拒绝推进 + `degraded`；恢复后推进 |
| `test_n11_execute_failures_mark_version_unhealthy` | 真实 `POST /v1/execute`（provider 不可达）连续 3 次失败 ⇒ 存储层标记 + 回退（端到端） |

运行结果（真实输出见 §4）：

```
$ .venv/bin/python -m pytest tests/test_n11_health_wiring.py -v -p no:cacheprovider
platform linux -- Python 3.13.5, pytest-9.2.0, pluggy-1.7.0
collected 10 items
tests/test_n11_health_wiring.py ..........                               [100%]
10 passed, 1 warning in 3.39s   EXIT=0
```

---

## 2. N-12 第 1 轮报告 §10.1 与 commit 表旧表述 —— 已同步更正

- 位置：`docs/code_review_report_backend_20261119_1.md` §10.1 总览（MAJOR 行）与修复提交表 `5fa1d18` 行。
- 更正内容：
  - MAJOR 行追加「⚠️ **更正（第 3 轮审查 N-12）**」：该行原写「全部处置」容易被读成 M-05/M-06 此时已实现；
    实际 `5fa1d18` 只是检查点，**第 2 轮才真正实现**（`a9bec8f`），以 §10.5 更正块与
    `docs/repair_log_backend_20261119_2.md` §2/§3 为准。
  - `5fa1d18` 行改为删除线 + 「该表述不成立（第 2 轮 N-04 证伪、第 3 轮 N-12 同步更正）」，
    并写明该提交实际内容为 M-07 幂等键绑定目标/类型、M-09 Artifact 状态（检查点）。
- 一致性核对：`grep -n "5fa1d18\|M-05\|M-06"` 逐行复核，§10.1 / 提交表 / §10.5 三处措辞已互相一致，
  不再出现「按目录顺序阅读先看到与事实相反结论」的情况；§5.1 相关行（`:543`/`:544`）此前已带 N-04 更正块，本轮未改。
- 待更正仓库内其他事实性陈述：`docs/repair_log_backend_20261119_2.md` §2 已补 N-11 补充块（见 §3），
  第 3 轮审查报告本身（`docs/code_review_report_backend_20261119_3.md`）属审查方记录，本轮**不修改**；
  其中 §4.2「`mark_unhealthy()` 在生产链路没有调用方」为审查时点快照，已由本轮 §1 接线闭环。

---

## 3. N-13 第 2 轮修复日志 §7「提交记录」占位 —— 已补齐

- `docs/repair_log_backend_20261119_2.md` §7 原为占位符「（见 kanban_complete 的 metadata.commits；每批修复单独 commit）」。
- 已替换为表格：`a9bec8f`（M-05/M-06/N-01）、`aaadfae`（N-02~N-10 + MINOR-2/7/9/11）、
  `e2339ca`（canary flake 真根因 + R2 证据刷新）、`238a76e`（§11.2 回归数据更新），
  并注明 4 个 commit 仅本地 `main`、未 push，第 3 轮报告由审查方在 `0756a59` 单独提交。
- 同时在该文档 §2（last_good 双指针）追加「第 3 轮 N-11 清理轮」补充块，说明窗口健康输入已补齐，
  与本轮清理日志互指（避免下一轮读者仍按旧措辞理解）。

---

## 4. 回归验证（本轮亲跑，日志均在本仓库 `docs/evidence/n11_n13_cleanup/`）

| 项 | 命令 | 结果 | 证据文件 |
|---|---|---|---|
| 全量 pytest | `.venv/bin/python -m pytest -p no:cacheprovider`（`pyproject.toml` addopts 已含 `-q`） | **288 passed / 1 warning / 0 failed / 0 skipped，EXIT=0**（`01:19:05Z → 01:22:19Z`，190.87s；进度点 72×4 = 288，无 `F`/`E`/`s`；pytest 自带汇总行 `288 passed, 1 warning in 190.87s (0:03:10)`） | `pytest_full_cleanup.log` |
| N-11 专项 | `.venv/bin/python -m pytest tests/test_n11_health_wiring.py -v -p no:cacheprovider` | **10 passed，1 warning，EXIT=0**（3.39s；连跑 3 次均 EXIT=0） | `pytest_n11_verbose.log` |
| E2E `run_story` | `.venv/bin/python -m tests.e2e.run_story` | **44 PASS / 0 FAIL，`RESULT: PASS`，EXIT=0**（`01:16:02Z → 01:16:39Z`） | `e2e_story_cleanup.log`、`tests/e2e/artifacts/e2e_story_evidence.{json,md}`（已随本轮提交刷新） |

回归口径与上一轮的关系：第 3 轮审查基线为 **278 passed**；本轮新增 `tests/test_n11_health_wiring.py` 10 个用例，
总数为 **288**，即「基线 + 新增」全部通过，无既有用例回退，warnings 仍只有 1 条第三方弃用。
E2E 44 项与第 3 轮基线完全一致（新增用例不改变 E2E 故事），说明健康信号接线未改变正常链路行为。

---

## 5. 提交记录（本地 `main`，未 push）

| commit | 内容 |
|---|---|
| `bf884dd` | **N-11 健康信号接线**：`runtime/config_store.py`（`note_execution_result` / 阈值 / `execution_failure_streak` / `config_summary` 暴露 / apply 重置）、`runtime/service.py`（`/v1/execute` 结果与异常接入）、`runtime/control_client.py`（`pending_good_ready` 判定、`_resume_pending_health` 重连复核、`_components` 上报 `unhealthy`）、`console/services/runtime_service.py`（组件异常拒绝推进 `last_good`）、`tests/test_n11_health_wiring.py`（10 例） |
| 本日志所在 commit | **N-12 + N-13 文档同步**（第 1 轮报告 §10.1/commit 表；第 2 轮修复日志 §7 提交表与 §2 N-11 补充块）＋ 本清理日志 ＋ `docs/evidence/n11_n13_cleanup/` 与 `tests/e2e/artifacts/` 证据刷新 |

说明：上轮崩溃遗留的未提交改动（6 个修改文件 + 1 个新测试文件）经复核为已完成工作，先作检查点 commit `bf884dd` 保护，
再补齐 N-12/N-13 文档与证据。全部改动只在本地，**未 push**。

---

## 6. 如实登记的边界与残留（不扩大范围）

1. **连续失败计数是进程内状态**（`_execution_failures`）：Runtime 重启后归零；但 `unhealthy_version_id` 已落盘，
   重启后 `_components()` 仍上报 `unhealthy`，`_resume_pending_health()` 也不会把该版本推进为 `last_good`，
   因此判定结论不会被重启「洗白」。若需跨重启保留失败次数，需新增落盘字段（属后续增强，不在本轮 3 项范围内）。
2. **阈值语义为「连续失败」而非「错误率」**：默认 3 次，可用 `FA_CONFIG_HEALTH_FAILURE_THRESHOLD` 调整，
   设 0 显式关闭该信号；这是刻意保守的最小实现，未引入窗口统计。
3. **Console 侧只阻断 `last_good` 推进，不自动下发回滚**：`Runtime.applied_version_id` 保留实况、
   `status=degraded`，回滚仍由运维/对账触发（与 M-06 的「回滚目标正确」要求一致）。
4. **未修改第 3 轮审查报告**（审查方记录，保留时点快照），其 N-11 条目在本日志 §1 逐条对应闭环。
5. **未 push**：按任务要求全部 commit 留在本地，等待 lead 统一推送 GitLab。
