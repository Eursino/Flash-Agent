# 修复日志：v1.1.1 FIX-D9 企微白名单留空 = 允许所有人（人类裁决覆盖 AUD-004）

- 卡片：`t_54400bc3`（后端 / FIX-D9）
- 人类裁决（2026-11-27，**安全权衡已告知**）：``allowed_users`` **留空 = 允许所有人入站**；
  一旦登记用户 = **仅白名单内用户**。明确覆盖 AUD-004 / 需求 §6.4 的 fail-closed 默认。
- 需求：`docs/requirements_v1.1.1.md` D9；`docs/requirements_coverage_audit.md` AUD-004 行已加覆盖标注
- 基线 / 分支：backend main `b81a007` → `v1.1.1/fix-d9`
- 实现 commit：`1283e19`（main 未动、未 push；前端提示在 FIX-D9-FE 卡）
- 工作目录：`backend/flash-agent-backend`（隔离 worktree，避免与并行卡共享 checkout 竞争）

## 1. 安全策略变更（本卡最重要的结论）

| 项 | 基线 b81a007（AUD-004） | v1.1.1 FIX-D9（人类裁决） |
|---|---|---|
| `allowed_users` 留空 | **未配置 = fail-closed**：拒绝全部入站 + 回执「通道未配置允许用户，请联系管理员」 | **允许所有人入站**（不再有「未配置」拒绝分支/回执） |
| `allowed_users` 非空 | 仅白名单；未命中静默忽略（0 回执 0 模型调用） | **不变** |
| `allowed_groups` / `require_mention` | 群白名单 + 群聊必须 @ | **不变**（与用户白名单正交，开放态不绕过） |
| 可审计性 | 空白名单 WARNING「按 fail-closed 拒绝」 | 空白名单（开放态）**首次入站 WARNING**「按 FIX-D9 放行所有入站用户（覆盖 AUD-004）」；Console `channel.create` / `channel.update` 审计 `detail` 带 `whitelist_policy`（`open_all` / `restricted` + 人数） |

**运维含义（务必告知部署方）**：升级后，所有 `allowed_users` 为空的历史通道会**开始放行所有入站用户**
（这正是本次人类裁决要的效果）。若需要限制访问，请在通道配置里登记允许用户；从「留空」改为
「非空白名单」即刻收紧，审计会记录 `whitelist_policy_before=open_all → after=restricted`。

## 2. 实现

### 2.1 Runtime 白名单语义（`runtime/channels/wecom.py`）

- 删除 `ALLOWED_USERS_UNCONFIGURED_NOTICE` 与 `handle()` 里的 `ALLOWED_USERS_UNCONFIGURED`
  拒绝/回执分支（含 AUD-005 R1 MINOR-1 的「群聊空白名单不投递回执」特例）。
- 新增 `_normalized_allowed_users()`：去空白、丢弃空白条目（`["  ", ""]` == 没登记用户）。
- `_allowed()`：**空白名单直接跳过用户校验**（放行），非空白名单保持 `USER_NOT_ALLOWED`
  静默忽略；群聊门禁（`_group_gate_reason`）在两条路径上都执行。
- 开放态可审计：`OPEN_WHITELIST_WARNING`（含「覆盖 AUD-004 fail-closed」字样），
  `_open_whitelist_noted` 保证只打一次；放行语义不因告警改变。
- 去重/媒体下载顺序不变：仍是「鉴权通过后才 mark dedupe、才下载附件」。

### 2.2 契约（`shared/protocols/channel_schema.py` + `docs/contracts/openapi.json`）

`allowed_users` 的 SettingSpec 描述改为
「**留空 = 不限制用户（允许所有人入站）**，一旦登记用户则**仅白名单内用户**可触发
（v1.1.1 FIX-D9 人类裁决 2026-11-27，覆盖 AUD-004 的 fail-closed 默认…）」。
该描述同时出现在 `GET /api/v1/channels/settings-schema`、`x-channel-settings-contract`
与 OpenAPI 三处（单一契约源），两份 `openapi.json`（仓库副本 + 项目级副本）均由
`scripts/export_openapi.py` 重新导出。

> Console 侧**从未**强制 `allowed_users` 非空（`string_list` 无 `minItems`，`default=[]`），
> 因此 D9 范围 2 的「若曾强制非空则放开」= 确认无此约束，无需改校验；改的是描述 + 审计标注。

### 2.3 Console 审计标注（`console/api/routes/resources.py` + `console/services/resource_service.py`）

新增 `channel_whitelist_policy(settings)` → `{"whitelist_policy": "open_all"|"restricted",
"allowed_users_count": N}`：

- `channel.create` 审计 `detail={"whitelist_policy": ...}`（建通道即留空 = 标注「对所有人开放」）；
- `channel.update` 审计 `detail={"whitelist_policy_before": ..., "whitelist_policy_after": ...}`
  （策略收紧/放开的前后快照，AUD-004 被人类决策覆盖这件事在审计面可追溯）。

## 3. 证伪（基线红 → 修复绿，均为实测）

同一份新增用例 `tests/test_fix_d9_open_whitelist.py`（9 例）：

| 树 | 结果 |
|---|---|
| 基线 `b81a007`（干净 worktree，仅拷入用例） | **7 failed / 2 passed** |
| 修复 `1283e19` | **9 passed** |

基线红的 7 条正是被裁决改变的行为：
`empty_whitelist_allows_every_inbound_user`（基线 rejected）、
`whitespace_entries_are_treated_as_empty`、`group_gates_are_orthogonal_to_open_whitelist`、
`contract_default_whitelist_is_empty_and_adapter_treats_it_as_open`、
`open_whitelist_warning_logged_once`、`console_whitelist_policy_snapshot`、
`channel_audit_records_whitelist_policy_change`。
基线绿的 2 条是**不该变**的行为：`non_empty_whitelist_still_restricts_users`（命中/未命中）
与 `restricted_whitelist_has_no_open_warning`（收紧后不再打开放态告警）。

同时把 AUD-004 时代的 fail-closed 用例按裁决反转（而不是删除护栏）：

- `tests/test_wecom_channel.py::test_empty_whitelist_allows_every_user`（原
  `..._fails_closed_with_honest_receipt`）、`test_whitespace_only_whitelist_is_treated_as_empty`；
- `tests/test_wecom_runtime_wiring.py::test_empty_allowed_users_allows_inbound_over_long_connection`
  （真实长连接协议链：空白名单下用户现在收到 runner 回复，基线是「未配置」回执）；
- `tests/test_aud004_005_review_r1_fixes.py::test_open_whitelist_still_respects_group_gates`
  （MINOR-1 的「不能绕过群/@ 门禁」在开放态下依旧是硬约束）；
  `test_rejected_message_is_not_dedupe_marked` 改用**非空白名单**制造拒绝（MINOR-3 语义不变）。

## 4. 验证数字

| 项 | 命令 | 结果 |
|---|---|---|
| 新增证伪（基线） | `pytest tests/test_fix_d9_open_whitelist.py` @ `b81a007` | 7 failed / 2 passed |
| 新增证伪（修复） | 同上 @ `1283e19` | 9 passed |
| 定向回归 | wecom_channel / wecom_runtime_wiring / aud004_005_r1 / audit_aud004_005 / resources_api / profile_injection / bug_r4_002 / audit_tool_chain / sec005 / minor11 / m08_m11 | **148 passed / 2 skipped**（33 + 70 + 43 + 标准位置契约 2；两处 skip = worktree 契约路径副作用（已用 2 passed 补证）+ pg_dump 环境） |
| 契约同步 | `tests/test_openapi_contract_sync.py`（仓库 + 项目级两份） | 2 passed |
| PG 全量矩阵 | `scripts/test_matrix.sh postgres` | **1492 collected / 1483 passed / 9 skipped / 0 failed / 0 error**（1324.81s；JUnit 交叉核对） |
| 零泄漏 | `docs/evidence/v1.1.1_fix_d9/scripts/leak_check.py` | **scanned_files=32 / secret_values=6 / hits=0 / verdict=NONE**（`leak_check.log`） |

## 5. 边界与已知事项

- **共享契约文件竞争**：项目级 `docs/contracts/openapi.json` 是多个并行卡的导出目标。首轮矩阵
  期间它被另一张卡从 `b81a007` 重新导出（文件 mtime 03:41，内容无本卡新描述），导致
  `test_openapi_contract_sync` 的项目级参数唯一一红；本卡在矩阵后重导出并以标准位置 worktree
  证明「live spec == 仓库副本 == 项目级副本」（2 passed）。**合并进 main 后应再导出一次**，
  以最终 main 的 spec 为准。
- 群聊 `allowed_groups` 语义核实结论：需求 D9 只裁决**用户**白名单；`allowed_groups` 留空
  = 不限制群，非空 = 仅白名单群，群聊仍需 @（`require_mention`），本卡**不改**。
- F3（高危审批 approvers 限制）不在本卡；前端「留空=允许所有人」提示在 FIX-D9-FE 卡。
- 通道出站 `manager.send()` 在 `user_id` 缺省时仍回落到 `allowed_users[0]`（空白名单时为空串），
  与本次语义变更无关，未改。

## 6. 复跑方式

```bash
# 定点（含 PG 方言；口令只进子进程 env）
WT=/opt/data/profiles/backend_dev/cache/scratch/wt-d9
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
cd "$WT" && PYTHONPATH="$WT" FA_TEST_DB_DIALECT=postgres \
  "$PY" -m pytest -o addopts="" tests/test_fix_d9_open_whitelist.py \
  tests/test_wecom_channel.py tests/test_wecom_runtime_wiring.py \
  tests/test_aud004_005_review_r1_fixes.py

# 全量 PG 矩阵
cd "$WT" && PYTHON="$PY" FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
  scripts/test_matrix.sh postgres
```
