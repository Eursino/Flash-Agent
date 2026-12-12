# FlashAgent 后端 M2 验收对照（远程管理闭环 MVP）

日期：2026-11-19（UTC）
范围：EPIC B-03 / B-04 / B-05、C-02 / C-03、Runtime 管理客户端，以及开发计划 §10 第一条端到端故事。
前置：M1（`docs/m1_acceptance.md`）已完成。

## 1. 验收命令与结果

| 命令 | 结果 |
| --- | --- |
| `.venv/bin/python -m tests.e2e.run_story` | **RESULT: PASS**，32 项断言全部通过（含 AT-002/AT-009/AT-011） |
| `.venv/bin/python -m pytest` | **129 passed**，0 failed，0 skipped（`-o addopts=""` 下确认） |
| `.venv/bin/python scripts/export_openapi.py --output ../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json` | 36 paths 导出成功 |

E2E 证据文件（每次运行覆盖写入，可重复执行）：
- `tests/e2e/artifacts/e2e_story_evidence.json`（结构化，含 operation/job/config/session 实测字段）
- `tests/e2e/artifacts/e2e_story_evidence.md`（人类可读摘要）

E2E 输出摘要（2026-11-19 12:00 UTC 实跑）：

```
[PASS] Runtime 自动注册并 Online            [PASS] Node Online
[PASS] 初始配置 applied_version 上报          [PASS] Runtime 上报 CONFIG_APPLIED 且版本一致
[PASS] 本地有效配置 max_model_calls=3        [PASS] desired/applied 对账 in_sync
[PASS] last_good 缓存已更新                  [PASS] Agent 测试通过
[PASS] 真实 model_calls == 2                 [PASS] 真实 tool_rounds == 1
[PASS] TTFT/TTFV 已采集                      [PASS] Mock LLM 实际调用 2 次
[PASS] Mock MCP 实际调用 1 次                [PASS] 测试会话与生产 Session 隔离
[PASS] Supervisor 重启成功                   [PASS] 阶段上报 draining/stopping/starting/health_checking/online
[PASS] 容器确实被停止并启动                  [PASS] 重启后重新 Online
[PASS] 重启后 applied_version 保留            [PASS] 重启后配置保留（max_model_calls=3）
[PASS] 重启后 Session 保留                   [PASS] AT-009 同一 Idempotency-Key 返回既有 Operation
[PASS] AT-009 未重复执行重启                  [PASS] AT-002 一次性 Token 重放被拒绝
[PASS] AT-011 Console 断连期间 Runtime 继续服务 [PASS] AT-011 断连期间使用 last_good 配置
[PASS] AT-011 Console 恢复后 Runtime 自动重连  [PASS] Runtime 掉线后控制面标记 offline
RESULT: PASS
```

## 2. 任务项 → 实现 → 测试

| 任务项 | 主要实现 | 测试证据 |
| --- | --- | --- |
| B-03 一次性 Enrollment Token（仅存哈希、用后吊销）、设备凭证轮换 | `console/services/runtime_service.py`（`token_digest` 只存 SHA-256、`consume_enrollment_token` 置 `revoked_at`）、`console/api/routes/enroll.py` | `tests/test_control_protocol.py::test_enrollment_token_replay_and_rotation`；E2E「AT-002」 |
| B-03 统一消息信封（protocol_version/message_id/type/correlation_id/sequence/TTL）、重放保护、幂等 | `shared/protocols/envelope.py`（`Envelope`、`SequenceWindow`、`MessageIdCache`、`build_ack`）、`fa_control_messages` 持久化去重（migration 0003） | `tests/test_envelope.py`（13 例：版本/未知字段/TTL/序号重放/ACK 错误码）；`tests/test_control_protocol.py::test_hello_heartbeat_replay_and_isolation` |
| B-03 WSS 控制连接、HELLO/WELCOME、HEARTBEAT、ACK/NACK | `console/control/plane.py`、`console/control/hub.py`、`console/control/handlers.py`；心跳 15s / 离线阈值 45s 可配（`console/config.py: control_heartbeat_interval_seconds / control_offline_threshold_seconds`） | `tests/test_control_protocol.py`（HELLO/心跳/重放/设备隔离、断线后 offline 判定）；E2E「掉线后标记 offline」 |
| Runtime 管理客户端（注册/心跳/配置获取/双阶段应用/遥测批量/指数退避/last_good） | `runtime/control_client.py`、`runtime/config_store.py`、`runtime/service.py` | `tests/test_control_protocol.py::test_config_two_phase_apply_via_dispatcher`；E2E（CONFIG_APPLIED、last_good、AT-011） |
| B-04 三级继承 + 版本状态机 + Schema 校验 + 哈希/版本下发 + 对账 + 回滚 + 变更分类 | `shared/protocols/config_merge.py`（`resolve_effective_config`、`classify_config_change`）、`shared/protocols/config_schema.py`、`console/services/config_service.py`、`console/api/routes/config_m2.py` | `tests/test_config_center.py`（6 例：公司默认唯一、三级继承、非法状态迁移、failed/回滚、drift 对账、变更分类）；`tests/test_envelope.py` 中继承/分类/SHA 用例 |
| B-05 Job 状态机 + Idempotency-Key 强制 + 操作事件日志 | `console/services/operation_service.py`、`console/api/routes/ops.py`、`console/api/routes/jobs.py`（缺 header → 400 `IDEMPOTENCY_KEY_REQUIRED`） | `tests/test_operation_jobs.py`（9 例：幂等复用、状态机与事件、终态忽略迟到进度、unknown→reconcile_required、非法迁移拒绝） |
| B-05 L1~L4 测试编排（test_session_id 隔离、真实计数、写工具 Mock） | `console/services/test_service.py`、`runtime/test_executor.py`、`shared/protocols/tests.py` | `tests/test_operation_jobs.py::test_test_run_idempotent_and_session_isolation`、`::test_test_result_records_real_counts_and_hides_prompt`；E2E（真实 model_calls=2 / tool_rounds=1，Mock LLM 2 次 / Mock MCP 1 次） |
| C-02 Supervisor 身份/白名单（Docker Label、归属白名单、命令白名单） | `node/ownership.py`、`node/control_client.py`、`node/service.py` | `tests/test_node_security.py`（Label 归属校验、白名单解析、注入/未知 Runtime 拒绝、Label 不匹配阻断执行） |
| C-03 restart/drain/health/reconcile + 崩溃可恢复 + 不确定态 | `node/control_client.py`（draining→stopping→starting→health_checking→online 阶段上报）、`console/services/operation_service.py` | `tests/test_node_security.py::test_restart_reports_phases_and_is_idempotent`、`::test_backend_unavailable_returns_reconcile_required`、`::test_reconcile_action_when_unhealthy`；E2E 重启全阶段 |
| 端到端故事（开发计划 §10） | `tests/e2e/harness.py`（进程内 Console + 真实 WS 客户端 + Mock LLM/MCP + 进程级 Runtime/Node 生命周期模拟）、`tests/e2e/run_story.py` | 上述 E2E 全部 32 项断言 |

## 3. nanobot 真实链路（FR-001，M1 遗留）

- 环境：`.venv`（Python 3.13.5），`pip show nanobot-ai` → **0.4.1**，`direct_url.json` 指向
  `file:///opt/data/projects/flash-agent/upstream/nanobot`；上游工作树 HEAD = `607de63f`，未修改任何上游源码
  （`git status` 干净）。
- `tests/test_runtime_runner.py::test_real_nanobot_chain_runs_through_compat_layer` 实跑通过：
  断言 `nanobot_version()=="0.4.1"`、包位于 `site-packages`、`NativeRunnerAdapter._build()` 产出上游真实
  `AgentRunner`，经真实 `AgentRunner.run()` + 脚本化 `LLMProvider` 完成一次 DIRECT 调用，
  回到 FlashAgent `RunResult`（`engine=native`、`COMPLETED`、`physical_calls_observed=1`、`trace.model_calls=1`）。
- 原「未安装回退」用例改为 `monkeypatch` 模拟未安装，环境是否装 nanobot 都能确定性验证回退契约
  （`fallback_from=native`、`fallback_reason` 含「nanobot 未安装」）。

## 4. 相对基线 DDL 的偏离（供审查核对）

基线：`docs/schema_baseline_v1.sql` 的 25 张 `fa_` 表（migration 0001 逐句一致）。
M2 未修改任何基线表定义，仅以增量迁移补充控制面所需状态，详见 `docs/schema_deviations.md`：

- **0002_user_sessions**：新增 `fa_user_sessions`（SEC-001 会话撤销/强制退出需要服务端状态）。
- **0003_control_plane**：`fa_config_versions` 增 `apply_status/applied_at/rolled_back_at/applied_config_json`、
  `fa_runtimes` 增 `applied_config_json`；新增 `fa_control_messages`（控制消息持久化去重）。
  原因：基线 `fa_config_versions.status` 的 CHECK 只允许 draft/validated/published/retired，
  发布后生命周期用 `apply_status` 表达并由 API 统一暴露 `lifecycle_status`，避免重建被外键引用的基线表。

## 5. 已知限制 / 遗留

- 控制通道与运行时均为单进程内实现；多 Console 实例需共享连接注册与消息去重存储（SQLite 已持久化消息，
  但 Hub 连接表在内存）。
- E2E 用进程内生命周期模拟「Docker 启动/重启」（`harness.py` 模拟容器停止/启动与阶段上报），
  真实容器链路由 `deploy/` compose 冒烟脚本覆盖；尚未把 compose 容器纳入 E2E 主机端口隔离。
- E2E 结束时 uvicorn lifespan 取消会打印 `asyncio.CancelledError` 堆栈（停止服务器时的任务取消噪声，
  不影响断言与退出码 0），后续可改为优雅 shutdown 消除日志噪声。
- 未 push：按决策由 lead 审查后统一推送。
