# v1.3.5 FIX-CONVERSATION-APPROVAL 证据包

**结论**：企微审批改为**会话者模式**。`approvers` 与 `allowed_users` 皆空时：

1. 审批卡片**发给本次会话发起者**（不再 `no_approver` 静默不弹）；
2. 会话者本人可审批（文本「批准 <id>」/ 卡片按钮），`decided_by = decided_actor = 其企微 userid`；
3. 有白名单时口径不变（`approvers` 优先 → 回落 `allowed_users` → 名单外拒绝）；
4. 四眼 `require_four_eyes` 仍生效（审批人 ≠ 发起人）；单账号部署开四眼 = 无人可批（部署侧二选一）。

分支：`v1.3.5/conversation-approval` @ `cbbe7f8`（基 `v1.3.5/skill-workdir-ux` @ `639a19a`，未 push、未动 main）。

## 1. 证伪 before / after（`tests/test_v135_conversation_approval.py`）

| 用例 | 层 | before（v1.3.4 口径） | after |
|---|---|---|---|
| `test_before_fix_old_recipient_rule_yields_no_recipient` | 收件人规则 | 两者皆空 → `[]` | — |
| `test_before_fix_card_skipped_as_no_approver` | 发卡 | `no_approver` skip、0 张卡 | — |
| `test_before_fix_text_approval_denied_for_session_user` | 授权 | `approval_denied / NOT_APPROVER`，审批停 pending | — |
| `test_after_fix_card_sent_to_session_initiator` | 发卡 | — | 1 张卡发 `alice`，`card_tasks[approval_id].userid=alice` |
| `test_after_fix_session_initiator_can_approve_and_execute` | 授权+执行+审计 | — | `approval_executed`，工具执行 1 次，审计 `decided_by/decided_actor=alice` |
| `test_after_fix_card_click_by_initiator_executes` | 卡片点击 | — | `decided_via=wecom_card`，执行 1 次 |

`tests/test_v111_integrate_d9_f3p0.py` 交集口径同步切换：

- `test_before_fix_open_whitelist_denies_session_user`（monkeypatch 回放 v1.3.4 判定）→ `NOT_APPROVER`；
- `test_conversation_mode_session_user_can_approve` → `approval_executed` + `decided_by=decided_actor="anyone"`。

## 2. 白名单态回归（不松动）

- `test_explicit_approvers_still_restrict_cards_and_decisions`：`approvers=["boss=bob"]` → 只有 `boss` 收卡；`alice` 自批 `NOT_APPROVER`；`boss` 批准执行且 `decided_by=bob`。
- `test_allowed_users_fallback_still_restricts`：`allowed_users=["ZhuJun"]` → 只有 `ZhuJun` 收卡；`outsider` 入站被入口丢弃（`ignored`，既有 D9 口径）；`ZhuJun` 批准执行。
- `test_resolve_approver_matrix`：approvers > allowed_users > 会话者模式 > 空 userid fail-closed。

## 3. 四眼兼容

`test_four_eyes_still_requires_a_second_approver`（默认语料：`require_four_eyes=true`，无白名单）：

- 卡片仍发发起者 `alice`（TA 能看见）；
- `alice` 自批 → `approval_self_forbidden / SELF_APPROVAL_FORBIDDEN`，审批停 pending、未执行；
- 第二个企微会话用户 `bob` 批准 → `approval_executed`，`decided_actor=bob`。

口径：单用户场景开四眼**确实无法满足**——四眼要求两个身份；部署侧须二选一（关四眼 / 用第二个企微账号）。会话者模式不绕过四眼。

## 4. 数字

- 定向 PG 回归（13 个审批/通道文件）：**205 passed, 0 failed**。
- 全量 PG 矩阵：**2708 passed, 8 skipped, 0 failed**（JUnit `tests=2716 errors=0 failures=0 skipped=8`，`postgres_matrix.xml` 见本目录）。
- 新增文件定向：`tests/test_v135_conversation_approval.py` 11 passed（`targeted_tests.log` 中 19 passed 含 d9_f3p0 交集文件）。
- 契约：`scripts/export_openapi.py` 重导 **113 paths**，仓库副本与项目级副本一致，
  `md5 = 9dd557e32ef5cece35080c45bb331577`（仅 `approvers.description` 两处随口径更新）。

## 5. 安全口径

- 会话者模式 = 任何入站会话用户可审批（人类明确「不要白名单权限设置」）；审批单号是 `uuid4`，未收到卡片/回执者无从枚举；
- 审计仍落 `decided_by`（企微 userid 或映射账号）+ `decided_actor` + `decided_via`；
- 凭据零明文：本卡改动只涉及代码/测试/文档，未新增任何口令/令牌。
