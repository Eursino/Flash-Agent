# FlashAgent 后端代码审查报告（第 3 轮 · 修复复审）

## 1. 基本信息

| 项 | 内容 |
|---|---|
| 审查对象 | FlashAgent 后端（Console / Runtime / Node / shared / deploy / tests） |
| 仓库 | `/opt/data/projects/flash-agent/backend/flash-agent-backend`（本地 `main`，HEAD `238a76e`，工作区干净） |
| 复审范围 | 第 2 轮判定项 **M-05 / M-06 / N-01** 逐项独立核销 + N-02~N-10 与第 1 轮遗留 MINOR 处置核对 + 文档诚信核对 + 全量回归 |
| 复审方式 | 只读代码审查 + **4 个自建独立探针**（不复用开发方探针逻辑；脚本与输出见附录 A）+ **全量 pytest / E2E / canary 亲自复跑** + 旧版代码（`e56d3d5` 归档树）同参数 before 对照 |
| 审查日期 | 2026-11-19 |
| 审查结论 | ✅ **通过（approved=true）**：M-05 / M-06 / N-01 三项均在独立探针下真实修复；全量回归 278 passed / E2E 44/44 PASS；第 2 轮 9 个 MINOR 与 5 个第 1 轮遗留 MINOR 已闭环，6 项未修如实登记。本轮新增 **0 BLOCKER / 0 CRITICAL / 0 MAJOR / 3 MINOR + 1 SUGGESTION**（均为文档一致性与健康信号接线问题，不影响发布阻塞） |

> 说明：本报告结论只来自本轮真实命令输出；开发方证据文件仅用于「声明核对」，不替代独立复跑。

---

## 2. 结论摘要

| 类别 | 第 2 轮结论 | 本轮核销结果 |
|---|---|---|
| M-05 版本级 applied 聚合 | ❌ 未修复（1/3 台应用即 applied） | ✅ **已真实修复**（9 个聚合场景全部符合策略，见 §4.1） |
| M-06 last_good 双指针 | ❌ 未修复（last_good ≡ applied，回滚回坏版本） | ✅ **已真实修复**（应用坏版本后回滚目标 = 上一良好版本，见 §4.2） |
| N-01 写闸阻塞事件循环 | 🔴 MAJOR（/health 6ms → 1.68s） | ✅ **已修复**（独立复现 1873.7ms → 2.9ms，见 §4.3） |
| N-02~N-10（9 项 MINOR） | 新增 | ✅ 9 项全部闭环（代码/文档/用例逐项核对，见 §5.1） |
| 第 1 轮遗留 MINOR（11 项） | 0 修 / 1 部分 / 10 未修 | ✅ 5 项闭环（2/7/9/10/11）、6 项未修**如实登记**（见 §5.2/§5.3） |
| 文档诚信（§10.5 虚报） | ❌ 虚报 | ✅ §10.5 与第 1 轮修复日志 §9.4 已加更正块；但 §10.1/commit 表仍留旧表述（N-12） |
| 新增问题 | — | **0 BLOCKER / 0 CRITICAL / 0 MAJOR / 3 MINOR / 1 SUGGESTION** |

**approved = true 的依据**：第 2 轮唯一的 3 个阻塞项全部在独立探针下复现为「已修复」，且回归全绿；本轮新增项中没有安全、数据完整性或功能失效级别的问题。

---

## 3. 独立复跑结果（真实输出）

### 3.1 全量 pytest（亲自执行）

```
$ .venv/bin/python -m pytest -q -p no:cacheprovider
........................................................................ [ 25%]
........................................................................ [ 51%]
........................................................................ [ 77%]
..............................................................           [100%]
=============================== warnings summary ===============================
  fastapi/testclient.py:1  StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated
EXIT=0
```

- 进度点计数：72 × 3 + 62 = **278**（`[100%]`）；
- 无 `F` / `E` / `s` 字符 ⇒ **278 passed / 0 failed / 0 skipped**；
- warnings 仅 **1 条第三方弃用**（第 2 轮报告的 5 条中，3 条 `PytestWarning: asyncio 标同步函数` 与 `PytestCollectionWarning: TestRun` 已消失，佐证 N-09/MINOR-10）；
- 日志：`docs/evidence/r3_review/pytest_full_r3.log`。

### 3.2 E2E `run_story`（亲自执行）

```
$ .venv/bin/python -m tests.e2e.run_story
EXIT=0   [PASS] × 44   RESULT: PASS
```

| 检查项 | 结果 |
|---|---|
| `[PASS]` 条数 | **44** |
| `[FAIL]` | 0 |
| `database is locked` / `IntegrityError` / `read request performed write` | 0 / 0 / 0 |
| 关闭阶段 `CancelledError` 噪声 | **0**（N-09 过滤生效） |
| M-06 断言（真实 Console + 真实 Runtime 进程） | `AT-007 last_good 仍指向上一良好版本（M-06 双指针）` PASS；`AT-007 观察窗口通过后 last_good 推进到新版本` PASS |

日志：`docs/evidence/r3_review/e2e_r3.log`。运行后 `tests/e2e/artifacts/*` 被重写，已 `git checkout --` 还原，仓库保持干净。

### 3.3 canary flake（抽查复跑）

`tests/test_groups_canary.py`（4 用例）连续 **5 次**复跑：`EXIT=0 ×5`，5 份日志中 `database is locked` 命中数均为 **0**。与开发方「连续 10/10」声明一致（抽查 5 次，未复现 flake）。

### 3.4 本轮自建探针（全部独立实现，不复用开发方脚本）

| 探针 | 覆盖 | 关键输出 | 结果 |
|---|---|---|---|
| `probe_m05_m06_r3.py` | M-05 三台逐台应用 / 部分失败 / 重试收敛 / 单台兼容；M-06 Console 双指针 + Runtime 存储层 | `{"M-05":"PASS","M-06_console":"PASS","M-06_runtime_store":"PASS"}` | ✅ |
| `probe_m05_m06_r3b.py` | M-05 新增目标回落 / 全失败 / rolled_back 终态；M-06 迟到确认 / 未发布版本守卫 | 13 项断言 **13/13 ok**，`"verdict": "PASS"` | ✅ |
| `probe_hol_r3.py` | N-01：同一探针分别跑旧树（`e56d3d5` 归档）与当前树 | before `STALLED`（during 1873.7ms），after `PASS`（during 2.9ms） | ✅ |
| `probe_hol_concurrent_r3.py` | N-01 对抗：长写 + 40 并发已认证请求期间 /health | during p95 **5.468ms**（n=475），40 个已认证请求全 200 | ✅ |

---

## 4. 重点项逐项核销（独立探针证据）

### 4.1 M-05 版本级 `applied` 聚合 —— ✅ 已修复

**代码核查**（`console/services/config_service.py`）

- `mark_applying` / `mark_applied` / `mark_failed` 均改为调用 `_refresh_version_status(db, version)`（`:636`、`:688`、`:752`），返回值不再丢弃；
- `_evaluate_version_outcome()`（`:799-815`）按 `Runtime.desired_version_id == version_id` 的**全部目标**聚合：全 applied ⇒ `applied`；存在本版本失败目标 ⇒ `failed`；其余 ⇒ `applying`；无目标 ⇒ `None`（保持现状）；
- `_failed_target_ids()`（`:773-796`）只统计 `desired ∈ {None, version_id}` 的分配记录，避免把上一版本历史失败算进当前版本；
- `rolled_back` 为终态（`:823-825`、`mark_applying :627-629`）。

**独立探针实跑**（`probe_m05_m06_r3.py`，3 台目标同组发布同一版本）

```
[M-05] publish                       -> apply_status=''          (lifecycle=published)
[M-05] mark_applied #1 (1/3)         -> 'applying'
[M-05] mark_applied #2 (2/3)         -> 'applying'
[M-05] mark_applied #3 (3/3)         -> 'applied'
[M-05] 1 applied + 1 failed + 1 pending -> 'failed'
[M-05] failed retried + rest applied -> 'applied'
[M-05] single target applied         -> 'applied'
RESULT M-05 = PASS
```

**对抗场景**（`probe_m05_m06_r3b.py`）

| 断言 | 期望 | 实测 |
|---|---|---|
| 3/3 applied | applied | applied |
| 新增第 4 台并 applied | applied | applied |
| 再新增第 5 台仅 applying | **applying（不得 applied）** | applying |
| 全部目标 failed | failed | failed |
| 全部目标回滚 | rolled_back | rolled_back |
| 回滚后迟到 `mark_applied` | **仍 rolled_back** | rolled_back |

⇒ 第 2 轮「1 台应用即置版本 applied」的缺陷**已消除**；部分失败按策略判 `failed`；扩容回落、终态保护均正确。

### 4.2 M-06 `last_good` 双指针 —— ✅ 已修复

**代码核查**

- Console `mark_applied`（`:656-663`）只推进 `applied_version_id`，**不再写 `last_good`**；唯一例外是该 Runtime 从未应用过任何版本（无上一良好版本可用，`bootstrap` 基线）；
- 新增 `promote_last_good()`（`:692-729`）：校验版本存在且 `published`；非设备上报路径要求 `version_id == runtime.applied_version_id`（迟到确认被拒）；
- `rollback_runtime()`（`:930-967`）不带目标时取 `runtime.last_good_version_id`，且回滚本身不改写 last_good；
- Runtime 侧 `apply_config` 只写 `applied` + `pending_good_*`（`runtime/config_store.py:124-177`）；`confirm_healthy()`/`mark_unhealthy()`/`rollback_to_last_good()`（`:201-252`）；控制客户端在 `CONFIG_APPLIED` 后启动 `_confirm_health_after_window()`（`runtime/control_client.py:491-539`，窗口 `FA_CONFIG_HEALTH_WINDOW_SECONDS`，默认 30s）。
- `record_heartbeat` 对设备上报的 `last_good_version_id` 走 `promote_last_good(..., reported_by_device=True)`（`console/services/runtime_service.py:297-303`），不再无校验落库。

**独立探针实跑**

```
[M-06] apply v1 (first ever)        applied=v1  last_good=v1   (bootstrap 基线)
[M-06] apply v2 (bad)               applied=v2  last_good=v1   (last_good_is_v2=False)
[M-06] rollback without target      from=v2     target=v1      (target_is_previous_good=True)
[M-06] rollback keeps last_good     last_good=v1
[M-06] late promote(v2) while applied=vg  -> None, last_good 不变
[M-06] device confirm promote(v2)   last_good=v2
[M-06] promote(unpublished)         -> None
RESULT M-06_console = PASS
```

Runtime 存储层（同探针）：

```
[store] apply v1          applied=v1 last_good=v1 (bootstrap)
[store] apply v2          applied=v2 last_good=v1 pending=v2
[store] window_ready_now  False      -> sleep 2.1s -> True
[store] confirm_healthy   last_good=v2
[store] apply v3 + mark_unhealthy  effective_sha=sha-v2（回退到上一良好版本），last_good=v2
[store] rollback_to_last_good      applied=v2
RESULT M-06_runtime_store = PASS
```

E2E 侧同样真实通过（§3.2 两条 AT-007 断言：应用瞬间 `last_good == 发布前基线 != 新版本`；窗口 3s 后推进到新版本）。

⇒ 第 2 轮「last_good 恒等于 applied、回滚回坏版本」的缺陷**已消除**；观察窗口的计时语义可复现（到期前 False / 到期后 True / 确认后才推进）。

> **语义边界（见 N-11）**：窗口的「健康输入」目前只有「进程存活 + 未被 `mark_unhealthy` 标记」，而 `mark_unhealthy()` 在生产链路**没有调用方**，因此对「应用成功但运行异常」的版本，窗口到期后仍会推进 last_good。核心要求（双指针 + 回滚到上一良好版本）不受影响，但文档措辞需收敛。

### 4.3 N-01 写闸阻塞事件循环 —— ✅ 已修复

**代码核查**

- `console/api/middleware.py:124`：`await run_in_threadpool(self._touch_last_seen, ...)`；`:139` 改用 `try_begin_immediate(db, timeout=TOUCH_GATE_TIMEOUT_SECONDS=0.2)`（取不到闸即跳过，活跃时间可丢弃）；
- `console/api/errors.py:110`：`await run_in_threadpool(_record_denied, ...)`（403 审计落库但不在事件循环等待）；
- 业务写路径仍用 `begin_immediate`（必须成功，超时映射 503）——语义未被放松。

**独立 before/after（同一探针、同一参数：外部连接 `BEGIN IMMEDIATE` 持有 2s，`session_touch_interval_seconds=0`）**

| 指标 | 旧树 `e56d3d5`（before） | 当前树 `238a76e`（after） |
|---|---|---|
| /health 基线 p95 | 2.739 ms | 3.194 ms |
| /health 写事务期间 p95 | **1873.679 ms**（仅 1 次采样：请求被卡住） | **2.922 ms**（661 次采样） |
| 膨胀倍数 | **×684** | ×0.9 |
| 触发 touch 的已认证请求耗时 | 2024.93 ms | 318.45 ms（200，等 0.2s 后跳过） |
| verdict | `STALLED` | `PASS` |
| 被测模块路径（防串用代码） | `.../r3/prefix_tree/console/__init__.py` | `.../flash-agent-backend/console/__init__.py` |

**对抗场景（长写 + 40 并发已认证请求同时触发 touch）**

```
health baseline p95 = 4.560 ms
health during      n=475  p50=3.087  p95=5.468  max=215.649 ms
authed  n=40  p50=375.917  p95=469.731 ms  status={200}
verdict = PASS
```

⇒ 即使 40 个已认证请求同时因写事务各等 0.2s 写闸，`/health` p95 仍为 5.5ms（线程池未被击穿）；单次 max 215ms 属线程池瞬时排队，不影响 4s 健康检查超时。**第 2 轮 6ms→1.68s 的全站阻塞已真实消除**（本轮独立测得 2.7ms→1873.7ms 的 before 与 2.9ms 的 after）。

---

## 5. MINOR 与遗留项处置核对

### 5.1 第 2 轮新增 N-02~N-10（9 项）

| 编号 | 声明 | 独立核对 | 结论 |
|---|---|---|---|
| N-02 `sse` 放行未实现 | Schema 拒绝 + 文档更正 | `console/api/schemas.py:569-590` 对 `stdio`/`sse` 均抛 400；`docs/schema_deviations.md` §未交付能力 明确登记 sse 理由/影响；用例 `test_minor_n02_sse_transport_rejected` 通过 | ✅ |
| N-03 `schema_deviations` 缺 0004/0005/未交付列 | 补齐 | 文档含 `## 0004_m3_resources`、`## 0005_artifact_status`、`## 未交付列（DTO 层缺口，M-11 遗留）` 表（`docker_version/containers/capacity`、`tags/components`） | ✅ |
| N-04 §10.5 虚报 | 更正 | 第 1 轮报告 `§10.5` M-05/M-06 两行已删除线 + 「该表述不成立（N-04）」+ 指向第 2 轮实现；`repair_log_backend_20261119_1.md §9.4` 有独立更正块。**残留**：同文档 §10.1 与 commit 表未同步更正 → N-12 | ⚠️ 主体闭环 |
| N-05 `effective_artifact()` 死代码 | 接入发布端点 | `console/api/routes/resources.py:198-206` 发布后查询生效版本并写审计 `effective_artifact_id/effective_version`；全仓调用方已存在 | ✅ |
| N-06 Hub 重启影响未进部署文档 | 补 §8.1 | `docs/deployment.md:287-300` 含 offline 抖动属预期 / unknown Operation 人工 reconcile / 自动对账未交付 | ✅ |
| N-07 compose 缺 `FA_MASTER_KEY` | 强制注入 | `deploy/docker-compose.yml:24` `${FA_MASTER_KEY:?必须设置…}`；`.env.example:27-31` 补齐主密钥与轮换变量 | ✅ |
| N-08 列表 N+1 | 批量查询 | `fleet.py:60-176`：Node 1 次 `IN` 查询；Runtime 固定 4 次聚合（分组 / desired 版本 / Operation 计数 / TestRun 计数），与页大小无关；单对象路径复用批量实现 | ✅（数字口径见 N-14） |
| N-09 E2E 关闭噪声 + 测试卫生 | 过滤 + 清理 | `tests/e2e/harness.py` 安装 `_ShutdownNoiseFilter`（幂等）；pytest 输出仅剩 1 条第三方警告；`TestRun.__test__ = False`（`models.py:542`）；`test_node_security.py` 模块级 `pytestmark` 已移除（改为注释说明） | ✅ |
| N-10 效果账本无上限 | 容量上限 | `runtime/effects.py:32` `MAX_EFFECT_ENTRIES=2000`；`_prune()` 只淘汰 `_PRUNEABLE_STATUSES` 终态条目，`started/unknown` 保留；用例 `test_n10_effect_ledger_capacity_prunes_only_terminal` 通过 | ✅ |

### 5.2 第 1 轮遗留 MINOR（11 项）处置核对

| # | 项 | 本轮实测状态 |
|---|---|---|
| 1 | 审计哈希链导出时现算 | ❌ 未修，§6 已登记（需迁移，排期下一迭代） |
| 2 | 主密钥版本顺序 | ✅ `secretbox.py:85-92` 拒绝 `previous <= 0`、`== current`、**`> current`**；用例通过 |
| 3 | 登录限流进程内字典 | ❌ 未修，§6 已登记（单实例部署语义正确） |
| 4 | `session_secret` 未参与会话签名 | ❌ 未修，§6 已登记（会话用服务端 token + `csrf_hash`） |
| 5 | bootstrap 口令未过强度校验 | ❌ 未修，§6 已登记 |
| 6 | MCP discovery SSRF 面 | ❌ 未修，§6 已登记（需全局 `MCP_WRITE`） |
| 7 | `config_drift`/`upgrade_readiness` 无 scope | ✅ `governance.py:29-46` 按 `visible_runtime_ids` 裁剪并重算计数；`:66-80` 补 404 + `require_scoped` |
| 8 | `provider.base_url` 静默回退 | ❌ 未修，§6 已登记 |
| 9 | README 过期 | ✅ `README.md:128` 更正为「venv 内已安装锁定基线 nanobot 0.4.1」 |
| 10 | 测试卫生 | ✅ 见 N-09：3 条 `PytestWarning` 与 `PytestCollectionWarning` 均已消失 |
| 11 | `openapi_url` 三目冗余 | ✅ `console/main.py:66` 生产环境 `None` |

**未修项登记准确性**：`repair_log_backend_20261119_2.md §6` 登记 6 项（1/3/4/5/6/8），与第 2 轮报告 §6 的 11 项清单逐项比对**无遗漏、无多报**（2/7/9/10/11 确有代码/文档证据）。另有 2 项能力延后（自动对账、Artifact 投递链路）单独列出，属实。✅

### 5.3 `docs/schema_deviations.md` 与部署文档

- 0004/0005 章节、未交付能力（stdio/sse）、未交付列三处均存在且与代码一致（迁移 `0005_artifact_status`、`ProfileArtifact.status/published_at`）。✅

---

## 6. 文档诚信核对（第 2 轮点名项）

| 检查点 | 结论 |
|---|---|
| §10.5 M-05/M-06「已实现」虚报是否更正 | ✅ **已更正**：两行均加删除线与「该表述不成立（N-04）」，并给出真相与第 2 轮实现位置 |
| 第 1 轮修复日志 §9.4 是否更正 | ✅ 增加「⚠️ 更正（第 2 轮审查 N-04 证伪）」块，说明 5fa1d18 未触碰 `config_service.py` 的 `apply_status/last_good` |
| §10.1 总览 + commit 表 | ❌ **未更正**：`:437` 仍写「MAJOR 11｜全部处置：9 项实现…」，`:446` 仍写「`5fa1d18` … M-05/M-06 版本级聚合与 last_good 双指针」，与 §10.5 更正块自相矛盾 → **N-12** |
| 未修项登记是否如实 | ✅ 6 项逐条有理由，与清单一致（§5.2/§5.3） |
| 修复日志「提交记录」 | ⚠️ `repair_log_backend_20261119_2.md §7` 仍是占位符 `（见 kanban_complete 的 metadata.commits…）`，未列出 `a9bec8f/aaadfae/e2339ca/238a76e` → **N-13** |
| 开发方证据文件本身 | ✅ `pytest_full_r2.log` 278 点、`e2e_story_r2.log` 44 PASS/0 CancelledError、`m05_m06_evidence.json` 状态序列、`n01_*.json` 前后对照，与本轮独立复跑一致（数值允许机器差异） |

---

## 7. 本轮新发现问题

### 🟢 MINOR

#### N-11 健康观察窗口缺显式健康信号：`mark_unhealthy()` / `pending_good_ready()` 无生产调用方
- 位置：`runtime/config_store.py:188-238`；`runtime/control_client.py:515-539`；`console/services/runtime_service.py:267-322`。
- 事实：全仓 `grep -rn "mark_unhealthy"` 的非测试命中 **0**；`pending_good_ready()` 仅测试引用。窗口推进的唯一条件是 `_confirm_health_after_window` 睡满 30s 后 `applied_version_id` 未变且 `unhealthy_version_id` 未置位；而 `unhealthy_version_id` 只有 `mark_unhealthy()` 会写。
- 影响：
  1. 「应用成功但运行异常」（例如模型端点错误、工具全失败）的版本，窗口到期后仍会成为 `last_good`，此后不带目标回滚会回到该坏版本——与「回滚到上一良好版本」的运维直觉存在偏差；
  2. 组件级异常（心跳 `components` 报 `error/unhealthy` 时 Console 只把 Runtime 置 `degraded`，`runtime_service.py:276-279`）没有参与 last_good 决策；
  3. Runtime 在窗口内重启时，`pending_good_*` 已落盘但无重连复核路径，`last_good` 会停在旧版本直到下一次应用。
- 缓解事实：进程崩溃会使 `_confirm_health_after_window` 任务消失（隐式「崩溃即不推进」），因此风险限于「活着但降级」。
- 建议：把 runner 连续失败 / 心跳组件异常接入 `mark_unhealthy`；或在 `record_heartbeat` 收到 `degraded` 时拒绝/回退该 `last_good`；并补「应用成功但组件异常 ⇒ 窗口后 last_good 不推进」的用例。
- 说明：本项**不影响** M-06 的验收要求（双指针 + 回滚目标正确已独立验证），故不构成阻塞。

#### N-12 第 1 轮报告 §10.1 与 commit 表仍保留「M-05/M-06 已于 5fa1d18 实现」的旧表述
- 位置：`docs/code_review_report_backend_20261119_1.md:437`、`:446`。
- §10.5 已更正，但同文档 §10.1/提交表未同步，读者按目录顺序阅读会先看到与事实相反的结论。
- 建议：在 §10.1 表格与 `5fa1d18` 行加同样的「不成立/第 2 轮实现」注记，保持单文档内一致。

#### N-13 第 2 轮修复日志 §7「提交记录」仍是占位符
- 位置：`docs/repair_log_backend_20261119_2.md:233-237`。
- 实际提交为 `a9bec8f`（M-05/M-06/N-01）、`aaadfae`（N-02~N-10 + MINOR）、`e2339ca`（canary flake）、`238a76e`（回归数据）。
- 建议：把四个 commit 与内容写入 §7（与本次「只本地 commit、不 push」的纪律一致）。

### 🔵 SUGGESTION

#### N-14 批量查询次数口径不一致（不影响行为）
- `fleet.py:102` docstring 写「固定 5 次聚合查询」，实际为 4 次（分组 / desired 版本 / Operation 计数 / TestRun 计数）；第 2 轮报告 §11.1 也写「固定 5 次聚合」。建议统一为 4（或说明含主列表查询共 5 次）。

---

## 8. 开发方声明核对

| 声明（repair_log 2 / 报告 §11） | 核实结果 |
|---|---|
| 全量 pytest 278 / 0 failed / 0 skipped | ✅ 属实（本轮独立跑 278 点、EXIT=0、无 F/E/s） |
| E2E 44/44 PASS、0 锁错误、0 关闭噪声 | ✅ 属实（本轮独立跑 44 PASS、EXIT=0、0 CancelledError） |
| M-05/M-06 探针 PASS（published→applying→applying→applied→failed→applied） | ✅ 属实（独立探针同序列；另加 6 个对抗场景全过） |
| N-01 before 1862.9ms → after 3.6ms | ✅ 属实且可复现（本轮 before 1873.7ms、after 2.9ms；旧树/新树同参数） |
| canary flake 连续 10/10 | ✅ 抽查 5/5 通过、0 锁错误（未复跑满 10 次） |
| N-02~N-10 + MINOR-2/7/9/11 全部处置 | ✅ 代码/文档/用例逐项核对通过（N-04 主体通过，残留 §10.1 见 N-12） |
| 「坏版本（应用后运行异常，由 mark_unhealthy 标记）不会推进」 | ⚠️ **有条件成立**：机制存在，但生产链路无 `mark_unhealthy` 调用方（N-11），文档宜标明「当前仅崩溃/显式标记场景生效」 |
| commit 列表见 metadata | ⚠️ 修复日志 §7 未落实际 hash（N-13） |

---

## 9. 亮点（应保持）

1. **M-05 聚合设计收敛**：目标集合取「desired 指向该版本的全部 Runtime」，而不是「上报了的那台」；失败判定绑定分配记录并按 `desired` 归属，避免历史失败串味；`rolled_back` 终态保护防止迟到回执复活。扩容回落（applied → applying）也有明确注释与实测。
2. **M-06 双指针干净**：`mark_applied` 不碰 last_good，唯一 bootstrap 例外有充分理由；`promote_last_good` 对「迟到确认」「未发布版本」双重守卫；Runtime 侧 `effective_config()` 在异常标记后立即回退 last_good，AT-011 断连续服语义保持。
3. **N-01 修法对症**：last_seen 这类可丢弃写改 `try_begin_immediate(timeout=0.2)` + 线程池，业务写仍坚持强一致；既消除事件循环阻塞，又没有为了性能牺牲写语义。对抗探针（40 并发）下 /health p95 5.5ms，余量充足。
4. **证据习惯**：第 2 轮修复日志给出 before/after 对照与可复跑探针，且主动复核 canary flake 的真根因（第 5 处写块），并在文档中加入诚信声明与 S6 未修项理由。

---

## 10. 总体结论

**approved = true**（通过）

| 维度 | 结果 |
|---|---|
| 阻塞项（BLOCKER/CRITICAL/MAJOR） | **0** |
| M-05 / M-06 / N-01 | 3/3 独立探针验证通过（不是采信声明） |
| 回归 | pytest 278 passed / E2E 44/44 PASS / canary 5/5 / 备份与并发未回归 |
| 安全审查 | 无新增 SQL 注入/越权/硬编码/错误信息泄漏面；权限与 scope 改动（MINOR-7）方向正确 |
| 遗留 | 6 项第 1 轮 MINOR 如实登记（可接受）+ 2 项能力延后；本轮 3 MINOR/1 SUGGESTION 均为文档一致性与健康信号接线，不阻塞发布 |

建议后续（非阻塞）：N-11 接入真实健康信号（或收敛文档措辞）、N-12/N-13 文档同步、N-14 口径统一。

---

## 附录 A：本轮探针与证据（可原样重跑）

| 文件（`docs/evidence/r3_review/`） | 用途 |
|---|---|
| `probe_m05_m06_r3.py` / `.json` | M-05 三台逐台应用、部分失败、重试、单台兼容；M-06 Console 双指针 + Runtime 存储层 |
| `probe_m05_m06_r3b.py` / `.json` | M-05 新增目标回落/全失败/rolled_back 终态；M-06 迟到确认/未发布版本守卫 |
| `probe_hol_r3.py` / `hol_before_r3.json` / `hol_after_r3.json` | N-01 事件循环阻塞 before/after（before 跑 `e56d3d5` 归档树） |
| `probe_hol_concurrent_r3.py` / `hol_concurrent_after.json` | N-01 对抗：长写 + 40 并发已认证请求时 /health |
| `pytest_full_r3.log` | 全量 pytest 真实输出 |
| `e2e_r3.log` | E2E `run_story` 真实输出（44 PASS） |
| `canary_run1.log` | canary flake 抽查日志（另 4 次结果：EXIT=0、0 锁错误） |

复跑命令：

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
.venv/bin/python -m pytest -q -p no:cacheprovider
.venv/bin/python -m tests.e2e.run_story
.venv/bin/python docs/evidence/r3_review/probe_m05_m06_r3.py
.venv/bin/python docs/evidence/r3_review/probe_m05_m06_r3b.py
.venv/bin/python docs/evidence/r3_review/probe_hol_r3.py \
    --root /opt/data/profiles/backend_reviewer/cache/scratch/r3/prefix_tree --label before --hold 2
.venv/bin/python docs/evidence/r3_review/probe_hol_r3.py \
    --root /opt/data/projects/flash-agent/backend/flash-agent-backend --label after --hold 2
```

> `prefix_tree` 为 `git archive e56d3d5` 的只读归档（未改动业务仓库、未创建 worktree 元数据）。

## 附录 B：审查纪律声明

- 未修改任何业务代码；仓库 `git status` 在审查前后均为干净（E2E 产物已还原）。
- 未创建任务、未 push；报告按任务要求复制到后端仓库 `docs/` 并仅本地 commit。
- 所有结论均来自本轮真实命令输出；开发方证据仅用于声明核对。

---

*审查人：backend_reviewer（后端代码审查工程师）· 2026-11-19 · 第 3 轮（修复复审）*
