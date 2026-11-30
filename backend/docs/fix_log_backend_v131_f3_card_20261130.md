# v1.3.1 F3 P1 收尾工程日志（后端）：门禁复跑与证据定稿

- 任务卡：`t_a40a1807`（收尾；实现前卡 `t_746b6584` 预算耗尽）
- 分支/worktree：`v1.3.1/f3-card` @ `.worktrees/t_746b6584`，实现 `116aa14`、证据骨架 `ff9ca55`
- 证据包：`docs/evidence/v131_f3_card/`（README + 原始日志/junit/md5/扫描）
- 实现说明：`docs/feat_log_backend_v131_f3_card_20261130.md`

## 0. 原则

**禁重做已提交成果。** 本卡只做三件事：核实主体完整 → 复跑各门禁并留原始证据 → 定稿证据/日志/检查点提交。
除证据与日志外**未改任何生产代码或测试**（`git status` 干净，仅 `var/` 运行期目录未跟踪）。

## 1. 恢复与状态核实

| 项 | 核实结果 |
|---|---|
| 分支 HEAD | `ff9ca55`（`116aa14` 实现 + `ff9ca55` 证据骨架/payload 键集断言） |
| 未提交改动 | 无代码改动；仅 `.worktrees/t_746b6584/var/`（测试运行期目录，不入库） |
| 前卡 PG 矩阵后台进程 | **仍在运行**（PID 25739，cwd=worktree，`FA_TEST_PG_URL`→测试服务器 192.168.112.55），从 ~7% 继续 |
| 迁移 head | `0018_canary_version_snapshot`；**0019 判定不需要**（理由见 `feat_log` §1.2 与证据 README §1 说明） |

处理：不打断、不重启该进程，等它跑完取完整结果（`/tmp/f3_pg2.log` 全文落入证据包）。
同时把 worktree 复制到 scratch 隔离副本（`f3_copy`），变异/定向回归/契约重导都在副本里跑，
避免与全量矩阵同时改写/读取同一棵树。

## 2. 门禁复跑结果

| 门禁 | 命令要点 | 结果 | 证据文件 |
|---|---|---|---|
| 证伪（变异）| 8 条变异逐条改源码→跑对应用例→恢复 | **8/8 全红**，基线 23 passed | `mutation_run.txt` |
| 定向回归 | 21 个相关测试文件，PG16 隔离 schema | **300 passed / 1 skipped / 0 failed**（92.32s） | `targeted_regression_pg.log`、`..._junit.xml` |
| 全量 PG 矩阵 | `-m "not sqlite_only"`，真实 PG16 | **2528 passed / 8 skipped / 0 failed / 0 errors**（22:06） | `pg_matrix.log`、`pg_matrix_junit.xml` |
| 契约 | `scripts/export_openapi.py` 重导 | 四份 md5 一致 **`40bd4a63f1bcee155199c01321a83589`**，112 paths | `contract_md5.txt` |
| 凭据 | secret/*.env 真实值扫描改动面 | 14 文件 **0 命中** | `secret_scan.txt` |

8 skipped 与基线一致（PG 客户端工具缺失类），非本卡引入；0 failed 0 errors。

## 3. 五约束抽查（不重做）

逐条对照证据 README §1 的锚点，抽查并全绿（`tests/test_v131_f3_card.py` 23 例）：

1. 出站 `button_interaction` 卡，`task_id=approval_id`（多人时 `<approval_id>-<n>`）——
   `test_pending_approval_sends_card_to_approver`、`test_multi_recipient_task_ids_are_unique`。
2. 入站 `template_card_event` 决策复用 P0 入口（approvers 白名单 / TTL / 审计 `source=wecom_card`）——
   **四眼（自批防护）在本次收尾时并未实现**（P0 就未做；`require_four_eyes` 当时是未知键，卡片
   决策与文本指令都放行自批）。本条原写法把「四眼」列进已复用能力，属口径失真；已由
   `t_a034411f`（v1.3.1/f3-card-fix）真正落地并证伪自批被拒，见
   `docs/fix_log_backend_v131_f3_card_fix_20261130.md`。锚点：
   `test_card_approve_executes_once_via_p0_engine`、`test_card_reject_does_not_execute`。
3. 5s 回帧：3.5s 预算内回最终卡，超时先回「处理中」再补发——
   `test_slow_decision_acks_processing_within_budget`。
4. 幂等：`msgid` 唯一台账 + `already_decided`——两条重复点击用例。
5. 先持久化后决策：`card_events.record()` 在任何决策之前，失败保留 pending——
   `test_event_is_persisted_before_decision_and_failure_keeps_it`。
6. 离线标识 + 重连刷新——`test_channel_status_exposes_card_attention_when_offline` 等 3 例。
7. userid 加密 fail-closed——2 例；另 `test_non_approver_short_userid_denied`。
8. feature flag 回退 P0 文本——`test_card_flag_off_falls_back_to_text`。

## 4. 遗留与风险

- **0019 迁移未建**：与任务卡字面预期不同，属设计取舍（Runtime 无 Console DB 连接，台账用原子 JSON）。
  若 lead 后续要求审计可查询，可另开卡把事件台账迁到 Console 侧（需 Runtime→Console 上报通道与 RBAC），
  不在本卡范围。
- 全量矩阵跑在共享测试服务器 `192.168.112.55` 的隔离 schema 上，运行期无残留（schema 由夹具
  `DROP SCHEMA ... CASCADE` 清理）；宿主机未起临时容器/长连接进程。
- 未 push、未改 `main`（main 仍 `32d42f4`）。
