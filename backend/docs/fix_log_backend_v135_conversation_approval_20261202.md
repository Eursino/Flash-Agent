# v1.3.5 FIX-CONVERSATION-APPROVAL 工程日志（2026-12-02）

## 背景与人类裁决

现网症状：企微里高危写操作挂起后**卡片不弹**，只有文本回执；回复「批准 <id>」也可能被拒。

诊断真因（承接 `docs/diag_local_exec_issues_20261202.md`）：

- 卡片收件人 = `approvers`（留空回落 `allowed_users`），**两者皆空 → 收件人列表为空**
  → `_send_approval_cards` 走 `no_approver` 静默跳过 → 永不弹卡；
- 同一口径下 `resolve_approver` 两者皆空 fail-closed → 会话者文本审批 `NOT_APPROVER`
  → 企微内没有任何可用的审批入口，只能去 Console。

人类裁决：**不要白名单权限设置，谁用企微会话谁就能审批**（会话者模式）。

## 改动

| 文件 | 改动 |
|---|---|
| `runtime/channels/wecom.py` | `resolve_approver`：两者皆空 → 会话者模式（入站会话用户可批，`decided_by`=其 userid）；`card_recipients` 新增 `session_user`，两者皆空回落会话发起者；`_send_approval_cards` 传审批项 `user_id`；相关 docstring 口径同步 |
| `shared/protocols/channel_schema.py` | `approvers` 设置描述改为会话者模式口径（含四眼说明） |
| `docs/deployment/07_config_secrets.md` | §4.4 授权口径 + §4.5 卡片收件人 / 四眼与会话者模式的关系 |
| `docs/contracts/openapi.json` | 重导（113 paths，仅 `approvers.description` 两处变化） |
| `tests/test_v135_conversation_approval.py` | 新增：before/after 证伪 + 白名单回归 + 四眼兼容 + 判定矩阵 |
| `tests/test_v111_integrate_d9_f3p0.py` | 交集口径切换为 before（回放 v1.3.4）/ after（会话者模式）双用例 |
| `tests/test_v135_skill_workdir_ux.py` | `no_approver` 参数化用例改为「审批项缺发起者」的脏数据分支（会话者模式下白名单皆空不再无收件人） |
| `docs/evidence/v135_conversation_approval/` | 证据包（JUnit + 定向日志 + 结论） |

未改：数据库 schema、API 路由、Console 侧审批入口、前端契约快照（后端仓库无该文件）。

## 口径说明

1. **卡片收件人**：`approvers` → `allowed_users` → 会话发起者（审批项落盘 `user_id`）。
   发起者缺失（历史/脏数据）时仍走 `no_approver` 可观测分支，绝不猜一个人发卡。
2. **授权**：两者皆空时任何入站会话用户可批（与 D9「空白名单放行入站」同口径）；
   有白名单时严格按白名单，名单外拒绝。
3. **审计**：仍记录 `decided_by`（企微 userid 或 `userid=username` 映射后的账号）、
   `decided_actor`、`decided_via=wecom_command|wecom_card`，`fa_audit_events` 同源。
4. **四眼**：`require_four_eyes=true` 时审批人 ≠ 发起人。会话者模式下卡片发给发起者，
   但发起者点不动；**单账号部署 = 无人可批**（四眼语义，部署侧须二选一：关四眼或用第二个
   企微账号）。已用 `test_four_eyes_still_requires_a_second_approver` 锁住「自批被拒 +
   第二人可批」。

## 验证

- 定向 PG：13 个审批/通道测试文件 **205 passed, 0 failed**；
- 全量 PG：**2708 passed, 8 skipped, 0 failed**（JUnit `tests=2716 failures=0 errors=0`）；
- 契约双副本 md5 一致：`9dd557e32ef5cece35080c45bb331577`（113 paths）；
- `py_compile` 全绿；本机 venv 未安装 `ruff`，未运行 ruff（不以未执行项冒充门禁）；
- 凭据：本卡未新增/回显任何口令或令牌。

## 分支与提交

- 分支：`v1.3.5/conversation-approval`（worktree `backend/flash-agent-backend/.worktrees/t_ea8abc9e`），
  基线 `v1.3.5/skill-workdir-ux` @ `639a19a`；代码提交 `cbbe7f8`；未 push、未改 main。
