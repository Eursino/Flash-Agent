# 后端第 2 轮审查问题 —— 修复工程日志（round 2）

- 审查报告：`docs/code_review_report_backend_20261119_2.md`（approved=false，2 MAJOR 未修复 + 1 新 MAJOR + 8 MINOR）
- 本轮范围：**只修报告点名项**（M-05 / M-06 / N-01 / N-02~N-10 / 文档诚信更正），不扩功能
- 基线 HEAD：`e56d3d5`（第 2 轮审查报告提交）；本轮修复提交见 §7
- 纪律：不 push、不改前端/upstream、每项均有可复跑用例或探针证据

> **诚信声明（针对 N-04）**：上一轮修复文档 §9.4 / 审查报告 §10.5 称 "M-05/M-06 已实现"，
> 与代码事实不符（`config_service.py` 的 `last_good`/`apply_status` 逻辑当时未改动）。
> 本日志只记录**本轮真实执行**的结果：每一条结论都对应 `docs/evidence/` 下的真实输出与用例名，
> 未跑通的不写成已修复。§2/§3 给出 before（审查实测）与 after（本轮实测）对照。

---

## 1. 总览

| 编号 | 级别 | 结论 | 证据 |
|---|---|---|---|
| M-05 | MAJOR | ✅ 已修复：版本级 `apply_status` 改为**全部目标 Runtime 聚合** | `docs/evidence/m05_m06_evidence.json`（场景 1/3 应用、3/3 应用、部分失败、重试收敛）；用例 `test_m05_*`（4 个） |
| M-06 | MAJOR | ✅ 已修复：`applied` 与 `last_good` 双指针 + 健康观察窗口 | 同上（应用坏版本 → 回滚到上一良好版本）；用例 `test_m06_*`（4 个） |
| N-01 | MAJOR（新） | ✅ 已修复：写闸移出事件循环 + 可丢弃写非阻塞 | `docs/evidence/n01_write_gate_hol_{before,after}.json`（2s 写事务期间 `/health` p95 1862.888ms → 3.314ms）；用例 `test_n01_*`（3 个） |
| N-02 | MINOR | ✅ `sse` 传输在 Schema 层拒绝 + 文档更正 | `test_minor_n02_sse_transport_rejected`；`docs/schema_deviations.md` |
| N-03 | MINOR | ✅ `schema_deviations.md` 补 0004/0005 与「未交付列」清单 | `docs/schema_deviations.md` |
| N-04 | MINOR | ✅ 文档诚信更正（§0 声明 + 第 1 轮日志 §9.4 更正块 + 审查报告 §11 对照） | `docs/repair_log_backend_20261119_1.md` §9.4、本文件 §0 |
| N-05 | MINOR | ✅ 简处：`effective_artifact()` 接入发布端点审计（不再是死代码），投递链路仍属后续迭代 | `console/api/routes/resources.py`、`test_artifact_publish_gates_effective_version` |
| N-06 | MINOR | ✅ `docs/deployment.md` §8.1 补「Console 重启后 offline 抖动属预期 / unknown Operation 需人工 reconcile」 | 文档 |
| N-07 | MINOR | ✅ compose 强制注入 `FA_MASTER_KEY`（`${VAR:?}`）+ `.env.example` 补键与轮换说明 | `deploy/docker-compose.yml`、`.env.example` |
| N-08 | MINOR | ✅ 列表端点 N+1 → 固定 5 次批量查询（Node 1 次、Runtime 4 次聚合） | `console/api/routes/fleet.py`、`tests/test_console_api.py`/`test_m08_m11_contract.py` 回归 |
| N-09 | MINOR | ✅ 关闭阶段 `CancelledError` 噪声过滤 + 移除模块级 `pytestmark`（3 条 PytestWarning）+ `TestRun.__test__ = False` | `tests/e2e/harness.py`、`tests/test_node_security.py`、`console/db/models.py`；pytest 输出仅剩 1 条第三方弃用警告 |
| N-10 | MINOR | ✅ 效果账本容量上限（只淘汰终态条目，未知效果必须保留） | `runtime/effects.py`、`test_n10_effect_ledger_capacity_prunes_only_terminal` |
| MINOR-2 | 第 1 轮遗留 | ✅ `FA_MASTER_KEY_PREVIOUS_VERSION` 必须 **<** 当前版本 | `test_minor_2_master_key_previous_must_be_lower` |
| MINOR-7 | 第 1 轮遗留 | ✅ `/config-drift` 按可见范围裁剪；`/runtimes/{id}/upgrade-readiness` 补 scope 校验 | `console/api/routes/governance.py` |
| MINOR-9 | 第 1 轮遗留 | ✅ README「本环境未安装 nanobot」等过期表述更正（venv 内为 0.4.1） | `README.md` §已知限制 |
| MINOR-11 | 第 1 轮遗留 | ✅ 生产环境不再暴露 `/openapi.json`（原三目两分支同值） | `console/main.py` |

未修（第 1 轮遗留 MINOR，按审查建议保留并给说明）：MINOR-1 审计哈希链导出时现算、
MINOR-3 登录限流进程内、MINOR-4 `session_secret` 未参与会话签名、MINOR-5 bootstrap 口令强度、
MINOR-6 MCP discovery SSRF 面、MINOR-8 `provider.base_url` 静默回退 —— 逐条理由见 §6。

---

## 2. M-05 版本级 `applied` 聚合

### 缺陷（审查实测）

```
[M-05] publish affected runtimes = 3 (expect 3)
[M-05] runtimes applied = 1/3
[M-05] version.apply_status = 'applied'   ← 1 台应用即置版本 applied
```

根因：`mark_applied()` 无条件 `version.apply_status = "applied"`，且
`_evaluate_version_outcome()` 的返回值被丢弃（该函数当时是死代码）。

### 修复

- `mark_applied` / `mark_applying` / `mark_failed` 统一改为调用
  `_refresh_version_status(db, version)`，由聚合函数决定版本状态；
  返回值不再丢弃，单台上报不再直接投影为版本终态。
- 聚合规则（`_evaluate_version_outcome`，`console/services/config_service.py`）：

  | 条件 | 版本 `apply_status` |
  |---|---|
  | 全部目标 `applied_version_id == version` | `applied` |
  | 其余情况，任一目标分配记录 `reconcile_status=failed`（且有 `last_error_code`） | `failed`（部分失败按策略判失败） |
  | 其余（部分已应用 / 全部在途） | `applying` |
  | 没有任何目标的 desired 指向该版本 | 保持现状（`None`） |

- 目标集合 = `desired_version_id == version.id` 的全部 Runtime（下发面），不是"报告了这一台的设备"。
- `rolled_back` 是终态：迟到的回执不会把它改回 `applied/applying`。
- 回滚时按「仍有目标指向该版本」决定部分回滚还是整体回滚（`rollback_runtime`）。

### 证据（本轮亲跑，`docs/evidence/m05_m06_evidence.json`）

```json
"m05": [
  {"step": "publish", "targets": 3, "version_apply_status": "published"},
  {"step": "mark_applied runtime#1", "applied_targets": "1/3", "version_apply_status": "applying"},
  {"step": "mark_applied runtime#2", "applied_targets": "2/3", "version_apply_status": "applying"},
  {"step": "mark_applied runtime#3", "applied_targets": "3/3", "version_apply_status": "applied"},
  {"step": "1 applied + 1 failed + 1 pending", "version_apply_status": "failed"},
  {"step": "failed target retried + remaining applied", "version_apply_status": "applied"}
]
"result": {"M-05": "PASS"}
```

用例：`tests/test_review_r2_fixes.py::test_m05_partial_apply_is_not_version_applied` /
`test_m05_partial_failure_marks_version_failed` / `test_m05_single_target_still_applies`，
以及 `tests/test_config_center.py::test_version_lifecycle_and_illegal_transition`（单台兼容）。

---

## 3. M-06 `last_good` 双指针

### 缺陷（审查实测）

```
[M-06] after applying v2: applied=True, last_good_is_v2=True, last_good_is_v1=False
[M-06] rollback(no target) -> target_version_id==v2 (bad version)? True
```

根因：`mark_applied` 同时写 `applied` 与 `last_good`；Runtime 侧 `apply_config` 把同一个
`entry` 同时赋给 `applied` 和 `last_good`；没有任何健康观察/推进逻辑。

### 修复

**Console 侧**（`console/services/config_service.py`）

- `mark_applied` 只推进 `applied_version_id`；**不再改写** `last_good_version_id`。
  唯一例外：该 Runtime 从未应用过任何版本（无上一良好版本可用）时，把当前版本作为可回退基线。
- 新增 `promote_last_good(db, runtime_id, version_id=None)`：校验版本存在且 `published`；
  非设备上报路径还要求 `version_id == runtime.applied_version_id`（迟到的确认被拒绝）。
- `runtime_service.record_heartbeat` 与 `HELLO` 收到设备申报的 `last_good_version_id` 时
  走 `promote_last_good(..., reported_by_device=True)`，不再无校验直接落库。
- `rollback_runtime` 不带目标时取 `last_good_version_id` —— 现在它确实指向"上一良好版本"。

**Runtime 侧**（`runtime/config_store.py` + `runtime/control_client.py`）

- `apply_config` 只写 `applied`，并记录 `pending_good_version_id` / 观察截止时间；
  首次配置才把当前版本作为基线（标 `bootstrap`）。
- `confirm_healthy()`：观察窗口通过后把该版本推进为 `last_good`（写 `promoted_at`）。
- `mark_unhealthy()`：应用后运行异常 → 标记 `unhealthy_version_id`，`effective_config()`
  立即回退到 `last_good` 的配置继续服务。
- `rollback_to_last_good()`：本地把 `applied` 退回 `last_good`。
- 控制客户端在 `CONFIG_APPLIED` 后启动 `_confirm_health_after_window()` 任务：
  窗口（`FA_CONFIG_HEALTH_WINDOW_SECONDS`，默认 30s）内版本未被替换且未被标记异常 ⇒ 推进 `last_good`。
- 心跳照常上报 `last_good_version_id`，因此 Console 侧的 `last_good` 由**设备健康证据**驱动。

> **补充（第 3 轮审查 N-11 清理轮）**：本节落地时 `mark_unhealthy()` 与
> `pending_good_ready()` 只有测试调用方，窗口的「健康输入」实际只有进程存活。清理轮已补齐生产接线：
> `runtime/service.py` 的 `/v1/execute` 把执行结果交给 `RuntimeStateStore.note_execution_result()`
> （连续失败达 `FA_CONFIG_HEALTH_FAILURE_THRESHOLD`，默认 3 ⇒ `mark_unhealthy`）+ 窗口判定改用
> `pending_good_ready()` + 重连后 `_resume_pending_health()` 复核 + 心跳组件异常时 Console 拒绝推进
> `last_good`。详见 `docs/repair_log_backend_20261119_3_cleanup.md`。

### 证据（`docs/evidence/m05_m06_evidence.json`）

```json
"m06": [
  {"step": "apply v1 (first ever)", "last_good_is_v1": true},
  {"step": "apply v2 (bad)", "last_good_is_v2": false, "last_good_is_v1": true},
  {"step": "rollback without target", "target_is_previous_good": true},
  {"step": "apply rollback target", "back_to_previous_good": true},
  {"step": "health confirmation promotes last_good", "last_good_advanced_only_after_confirm": true}
]
"result": {"M-06": "PASS"}
```

E2E（真实 Console + 真实 Runtime 进程，`tests/e2e/run_story.py`）新增两段断言：

- `AT-007 last_good 仍指向上一良好版本（M-06 双指针）`：应用新版本瞬间
  `last_good == 发布前基线 != 新版本`；
- `AT-007 观察窗口通过后 last_good 推进到新版本`：窗口（E2E 配 3s）过后 `last_good == 新版本`。

用例：`test_m06_last_good_stays_on_previous_good_version` /
`test_m06_promote_last_good_requires_health_confirmation` /
`test_m06_runtime_store_dual_pointer_and_rollback` /
`test_m06_runtime_rollback_returns_previous_good_after_bad_apply`。

---

## 4. N-01 写闸阻塞事件循环

### 缺陷与实测（before）

`AuthMiddleware.dispatch`（async）**同步**调用 `_touch_last_seen` → `begin_immediate`
会在事件循环线程里等写闸（最长 6s）；403 审计 `_record_denied` 同理。
探针 `scripts/probes/probe_write_gate_hol.py`（另一线程持有 `BEGIN IMMEDIATE` 2s，
并让 `session_touch_interval_seconds=0` 强制触发 touch）：

```
before: /health 基线 p50 2.781ms / p95 3.156ms
        /health 写事务期间 p95 = 1862.888ms   （590.3×）
        touch 请求耗时 2014.145ms
        verdict = STALLED
```

### 修复

1. `AuthMiddleware`：`await run_in_threadpool(self._touch_last_seen, ...)` —— 同步等待不再占用事件循环。
2. 会话活跃时间写改为**非阻塞尝试**：新增 `db.base.try_begin_immediate(session, timeout=0.2)`，
   取不到写闸/写锁即跳过本次（活跃时间是可丢的审计信息，不能为写一行拖慢请求）。
3. 403 审计 `_record_denied` 改为 `await run_in_threadpool(...)`（审计必须落库，但不在事件循环里等）。
4. 业务写路径不变：仍然是 `begin_immediate`（必须成功，超时映射 503）。

### 证据（after，同一探针同一参数）

```
after:  /health 基线 p50 2.648ms / p95 3.224ms
        /health 写事务期间 p95 = 3.314ms     （1.0×）
        touch 请求耗时 257.958ms（等 0.2s 写闸后跳过，不再无限排队）
        verdict = PASS
```

落盘：`docs/evidence/n01_write_gate_hol_before.json` / `n01_write_gate_hol_after.json`。
用例：`test_n01_try_begin_immediate_skips_when_gate_busy`、
`test_n01_health_unblocked_during_long_write`、`test_n01_touch_is_persisted_when_gate_free`
（另外保证改造后活跃时间在闸空闲时照常落库，不是"为了快就不写了"）。

---

## 5.1 回归（本轮亲自执行）

| 项 | 结果 | 证据 |
|---|---|---|
| 全量 pytest | **278 tests / 0 failed / 0 skipped**，EXIT=0（本轮复跑；项目 `addopts=-q` 下终端摘要行被抑制，278 由 `[100%]` 进度点计数） | `docs/evidence/pytest_full_r2.log` |
| E2E `run_story` | **44/44 PASS**、0 FAIL、`RESULT: PASS`，0 次 `database is locked`、0 条关闭噪声 | `docs/evidence/e2e_story_r2.log`、`tests/e2e/artifacts/e2e_story_evidence.json` |
| M-05/M-06 证据探针 | 本轮原样复跑：`M-05=PASS`（published→applying→applying→applied→failed→applied）、`M-06=PASS`（应用 v2 后 last_good 仍为 v1，回滚目标=v1，健康确认后才推进） | `docs/evidence/m05_m06_evidence.json` |
| N-01 前后对照探针 | before `STALLED`（during p95 1862.9ms vs baseline 3.16ms，×590）；after 本轮复跑 `PASS`（during p95 3.63ms vs baseline 3.29ms，×1.1） | `docs/evidence/n01_write_gate_hol_{before,after}.json` |

### 5.2 本轮追加：`tests/test_groups_canary.py` 偶发 `database is locked` 的真正根因

收尾复核时未直接采信「已 5 次通过」的结论，改为连续复跑该文件 5 次，第 3 次复现失败：

```
sqlite3.OperationalError: database is locked
  UPDATE fa_config_versions SET status=? WHERE fa_config_versions.id = ?
  tests/test_groups_canary.py:218  (db.commit())
```

根因：该文件有 **5 处** 直接写库的 fixture/测试块，工作区补丁只覆盖了前 4 处（`make_runtime` / `publish_version` / `clear_desired` / `set_applied`），**第 5 处**（`test_canary_pilot_must_be_ready_and_in_group` 里把版本状态改为 `validated`）仍是 DEFERRED 事务直接 `flush`，与后台控制面 tick 并发时中途升级写锁 → `database is locked`。已补 `begin_immediate(db)`，随后 **连续 10/10 次通过** 才算闭环。

教训：这类 flake 的验收标准必须是「N 次连续复跑 + 全量回归」，单次绿/少数次绿不构成证据。

---

## 6. 未修项与理由（第 1 轮遗留 MINOR，本轮未扩大范围）

| # | 项 | 处置 | 理由 |
|---|---|---|---|
| MINOR-1 | 审计哈希链导出时现算、未落库锚定 | 保留（已登记） | 需要新增列 + 迁移，属审计模型变更；当前导出链可校验，风险可接受，排期下一迭代 |
| MINOR-3 | 登录限流进程内字典 | 保留（已登记） | 单实例 SQLite 部署下语义正确；多实例需共享存储，属架构变更 |
| MINOR-4 | `session_secret` 未参与会话签名 | 保留 | 会话用服务端随机 token + `csrf_hash`（DB 存储），`session_secret` 只做配置基线校验；删除或接入都需契约决策 |
| MINOR-5 | bootstrap 口令未过强度校验 | 保留 | 口令由部署方一次性注入；强制强度会破坏既有 E2E/bootstrap 流程，建议与"自助改密"一起做 |
| MINOR-6 | MCP discovery SSRF 面 | 保留 | 需要全局 `MCP_WRITE` 权限且内网部署；完整防护（私有网段/重定向拦截）属安全加固专项 |
| MINOR-8 | `provider.base_url` 缺失静默回退 | 保留 | 开发/演示默认；生产由 compose 显式注入，回退已在 `metadata` 标注来源 |

---

## 7. 提交记录（本地 commit，未 push）

| commit | 时间（UTC） | 内容 |
|---|---|---|
| `a9bec8f` | 2026-11-19 21:51 | **M-05/M-06/N-01 必修项**：版本级 `apply_status` 按全部目标聚合（`config_service._refresh_version_status`）；`last_good` 双指针 + 健康观察窗口（Runtime `apply_config`/`confirm_healthy`/`mark_unhealthy`/`rollback_to_last_good`，Console `promote_last_good` 校验、`rollback_runtime` 指向上一良好版本）；写闸移出事件循环（`middleware.try_begin_immediate(timeout=0.2)` + `run_in_threadpool`）。带 `tests/test_review_r2_fixes.py`（424 行）与 N-01 before/after 探针 |
| `aaadfae` | 2026-11-19 22:03 | **N-02~N-10 + MINOR-2/7/9/11 清账**：sse 拒绝与 `schema_deviations` 补齐、`effective_artifact()` 接线、Hub 重启影响进部署文档、compose 强制 `FA_MASTER_KEY`、列表 N+1 批量化、E2E 关闭噪声过滤、效果账本容量上限；文档诚信更正（第 1 轮报告 §10.5 + 修复日志 §9.4）与本轮修复日志 |
| `e2339ca` | 2026-11-19 22:31 | **canary flake 真根因**：`tests/test_groups_canary.py` 第 5 处写库块补 `begin_immediate`；刷新 R2 证据（`pytest_full_r2.log`、`e2e_story_r2.log`、`m05_m06_evidence.json`、`n01_write_gate_hol_after.json`） |
| `238a76e` | 2026-11-19 22:31 | 第 2 轮审查报告 §11.2 回归数据更新为收尾轮实测 + canary flake 修复记录 |

说明：以上 4 个 commit 全部只提交在本地 `main`，**未 push**；第 3 轮审查报告由审查方在
`0756a59` 单独提交。第 3 轮审查通过后的 N-11/N-12/N-13 清理提交见
`docs/repair_log_backend_20261119_3_cleanup.md`。
