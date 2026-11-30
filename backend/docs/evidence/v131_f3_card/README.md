# v1.3.1 F3 P1 · 企微原生审批卡片（后端）证据包

- **任务卡**：`t_746b6584`（实现）+ `t_a40a1807`（收尾门禁）
- **分支**：`v1.3.1/f3-card`（基线 `6f27363`；实现 `116aa14`；证据骨架 `ff9ca55`；收尾提交见 §7；独立 worktree `.worktrees/t_746b6584`；未 push、main 未动）
- **取证依据**：`docs/f3_u1_probe_report.md`（U1–U4 真机，P1 可行 + §7 五约束）
- **设计依据**：`docs/design/v1.2/03_wecom_approval_card.md`（实现差异见 07 章 4.5 与 §13 记录）
- **实现**：`runtime/channels/wecom{,_protocol}.py`、`runtime/channels/transports.py`、
  `runtime/channels/manager.py`、`mocks/mock_wecom.py`、`shared/protocols/channel_schema.py`
- **用例**：`tests/test_v131_f3_card.py`（23 例）+ `tests/test_wecom_runtime_wiring.py` 键集更新

## 1. 五约束落实点

| 约束（取证 §7） | 实现锚点 | 证据用例 |
|---|---|---|
| 1) 事件 5 秒内回帧 | `WeComLongConnection._handle_card_event`：3.5s 预算内完成 → 回最终状态卡；超时先回「处理中」，完成后 `aibot_send_msg` 补发 | `test_slow_decision_acks_processing_within_budget`（`ack_within_5s` 日志 + 补发卡） |
| 2) 自带幂等（平台不去重） | `CardEventStore`（`msgid` 唯一、原子 JSON）+ 审批状态机 `already_decided` | `test_duplicate_event_same_msgid_does_not_decide_twice`、`test_repeated_click_different_msgid_is_already_decided` |
| 3) 更新体必须同类型完整卡 | `wecom_protocol.update_msg_body_error` / `template_card_error`；`WeComBotTransport.respond_update` 本地先校验；Mock 镜像 40058 | `test_update_body_must_be_same_card_type`、`test_mock_gateway_accepts_update_and_rejects_mismatch` |
| 4) 先持久化后决策（不重投） | `WeComChannel.handle_card_action` 第一步 `card_events.record()`；失败保留 `status=pending` + error | `test_event_is_persisted_before_decision_and_failure_keeps_it` |
| 5) userid 形态 fail-closed | `looks_like_encrypted_userid` + `approvers` 映射（miss 即拒绝）；加密长串给明确错误 | `test_encrypted_userid_denied_fail_closed`、`test_encrypted_userid_shape_detection` |
| 约束4 离线 | 卡片带时效文案；`status.card_attention=offline`；重连 `_refresh_approval_cards` 按状态刷新 | `test_channel_status_exposes_card_attention_when_offline`、`test_reconnect_refreshes_expired_card`、`test_refresh_skips_unchanged_cards` |
| feature flag 回退 | `approval_card_enabled`（默认 true）+ `approval_card_business_write`（默认 false）；关闭后 P0 文本指令不变 | `test_card_flag_off_falls_back_to_text`、`test_card_eligibility_flag_and_risk_gate` |

补充：出站卡片（`test_pending_approval_sends_card_to_approver`）、卡片无敏感值
（`test_card_builder_has_required_shape_and_no_sensitive_values`，工具参数仅 sha256 摘要）、
回调决策走 P0 同一入口（`test_card_approve_executes_once_via_p0_engine`：`decided_via=wecom_card`、
`decided_actor=ZhuJun`、`executed` 且工具只重放一次）、Mock 网关端到端
（`test_end_to_end_card_click_through_mock_gateway`）。

**迁移 0019 说明（与任务卡预期不同，理由先行记录）**：本卡**不新增** 0019 迁移，`console/migrations`
head 仍为 `0018_canary_version_snapshot`。原因：卡片事件台账落在 Runtime 本地原子 JSON
（`wecom_card_events.json`），Runtime 进程没有 Console DB 连接；为它新开 0019 会引入
「Runtime 直连 Console 数据库」的新安全面，而审批项本身同样不在 PG。详见
`docs/feat_log_backend_v131_f3_card_20261130.md` §1.2。全部迁移用例（含 head 升级/降级）在全量
PG 矩阵中 0 failed。

## 2. 证伪（变异）——8/8 全红

脚本：`/opt/data/profiles/backend_dev/cache/scratch/f3_mutations2.py`（逐条改源码 → 跑对应用例 → 恢复）
收尾复跑（`t_a40a1807`）：在 worktree 的隔离副本执行，避免与全量矩阵同时改写源码；原始日志 `mutation_run.txt`

```
BASELINE rc=0 23 passed
M1 卡片出站被摘除:                       rc=1 1 failed
M2 回调事件被忽略:                       rc=1 1 failed
M3 msgid 幂等被摘除:                    rc=1 1 failed
M4 5s 回帧预算被放宽（先决策后回帧）:     rc=1 1 failed
M5 先持久化后决策被摘除:                  rc=1 1 failed
M6 重连刷新被摘除:                       rc=1 1 failed
M7 加密 userid fail-closed 被摘除:       rc=1 1 failed
M8 feature flag 回退被摘除（两层 gate）:  rc=1 1 failed
MUTATION_RESULT ALL_RED_AS_EXPECTED
```

## 3. 定向回归

收尾复跑（PG16 真实库隔离 schema，21 个相关文件，原始日志 `targeted_regression_pg.log`）：

```
300 passed, 1 skipped, 0 failed in 92.32s
（tests/test_v131_f3_card.py 23 例全绿；企微协议/通道/创建默认值/媒体入站/P0 文本审批/
  DEF-014/DEF-015/审批别名执行/凭据规范化/安全语义/aud007/工具链审批/通道 scope/
  热加载/通道原子性/mocks/SEC-005 前后值/audit 调用绑定）
junit: tests=301 failures=0 errors=0 skipped=1
```

单文件基线：`23 passed`（`tests/test_v131_f3_card.py`，无 DB 依赖）。

## 4. 全量 PG 矩阵（真实 PG16 @ 192.168.112.55，隔离 schema）

```
FA_TEST_DB_DIALECT=postgres FA_TEST_PG_URL=postgresql+psycopg://<owner>@192.168.112.55:5432/flashagent?sslmode=disable \
  .venv/bin/python -m pytest -o addopts="" -m "not sqlite_only" \
  --junitxml=.../f3_junit/postgres_matrix.xml
```

结果（原始日志 `pg_matrix.log`，junit `pg_matrix_junit.xml`）：

```
2528 passed, 8 skipped, 0 failed in 1326.19s (0:22:06)
junit: tests=2536 failures=0 errors=0 skipped=8
```

8 skipped 为既有环境条件跳过（7 例需 `pg_dump`/`pg_restore` 客户端工具：备份/升级回滚链路；
1 例 `test_fs_guard::test_f_type_read_is_unsigned` 在 64 位平台无法复现符号位），明细
`pg_matrix_skips.txt`，与基线一致，非本卡引入。

## 5. 契约

- 重导：`python scripts/export_openapi.py --output <project>/docs/contracts/openapi.json --repo-output docs/contracts/openapi.json`
- 四份一致（`contract_md5.txt`）：仓库副本 / 项目级 `docs/contracts/` / 重导两份
  **md5 `40bd4a63f1bcee155199c01321a83589`**（112 paths）
- 变更：`x-channel-settings-contract` 新增 `approval_card_enabled` / `approval_card_business_write`；
  审批 `decided_via` 为自由字符串，新增 `wecom_card` 不改 schema。

## 6. 凭据

- `secret/*.env` 的 5 个口令/密钥真实值扫描改动面 **14 文件：0 命中**（`secret_scan.txt`）。

## 7. 收尾核对（`t_a40a1807`）

| 项 | 结果 |
|---|---|
| 未提交 WIP | 无（仅 `var/` 运行期目录未跟踪，不入库） |
| 五约束主体 | 逐条核对 §1 锚点与用例，抽查 `test_v131_f3_card.py` 23 例全绿；未重做实现 |
| 变异 | 8/8 红（复跑，§2） |
| 定向回归 | 300 passed / 1 skipped / 0 failed（§3） |
| 全量 PG 矩阵 | 2528 passed / 8 skipped / 0 failed / 0 errors（§4） |
| 契约 md5 | `40bd4a63f1bcee155199c01321a83589`，四份一致，112 paths（§5） |
| 凭据真实值 | 0 命中（§6） |
| push / main | 未 push、main 仍 `32d42f4` |

证据文件：`README.md`、`pg_matrix.log`、`pg_matrix_junit.xml`、`pg_matrix_skips.txt`、
`targeted_regression_pg.log`、`targeted_regression_pg_junit.xml`、`mutation_run.txt`、
`contract_md5.txt`、`secret_scan.txt`。
工程日志：`docs/feat_log_backend_v131_f3_card_20261130.md`（实现）、
`docs/fix_log_backend_v131_f3_card_20261130.md`（收尾门禁）。
