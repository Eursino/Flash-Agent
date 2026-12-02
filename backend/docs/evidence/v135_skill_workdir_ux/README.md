# v1.3.5 FIX-SKILL-WORKDIR-UX 证据包（后端）

卡号 `t_19a756c9`。诊断输入：`docs/diag_local_exec_issues_20261202.md`（人类架构质询成立的三根因）。

- 基线：`04a6bd6`（`v1.3.5/tools-allowed-default` 分支头，含 `33d0040` v1.3.4）
- 分支：`v1.3.5/skill-workdir-ux`（独立 worktree `.worktrees/t_19a756c9`，未 push、未动 main）
- 修复提交：见本文所在提交

## 1. 三根因与修复

### 1.1 P0/P1 技能物化架构缺陷（`LOCAL_EXEC_WORKDIR_INVALID` 真因）

旧数据流：`SKILL.md → body.profile.documents[kind=SKILL]`（只进 system_prompt、不落盘）；
白名单脚本 → `body.profile.skill_files[]`（唯一被物化）。但 `skill_workspace_hint` 对
**所有**技能宣称「已落盘」→ 纯文档技能 `skills/<name>/` 从不创建 → 模型照提示词传
`workdir=skills/<name>` 必然 `LOCAL_EXEC_WORKDIR_INVALID`（浪费一次人工审批）。

修复（诊断 A/B/C/D 判定树的 A 分支，P0+P1 同时做）：

1. **物化 SKILL.md**（`runtime/skill_workspace.py`）：`sync_skill_workspace` 把
   `documents[kind=SKILL]` 也写成 `skills/<name>/SKILL.md`（同 sha256 核验、同
   `.fa_manifest.json` 管理、同原子写/防穿越），纯文档技能因此也有真实目录；
   新错误码 `SKILL_DOC_INVALID` / `SKILL_DOC_SHA_MISMATCH` 只计入 errors 不阻断收敛。
2. **hint 对齐物化**（`shared/protocols/profile_prompt.py`）：`skill_workspace_hint` 新增
   `materialized` / `exec_skills`；只对真实落盘的技能说「已落盘」，纯文档技能明确
   「仅含 SKILL.md 文档、没有可执行脚本，不要为它们设置 workdir」，物化失败的名字明确
   「未落盘（仅文档参考，没有工作区目录）」。
3. **先物化再拼提示词**（`runtime/config_store.py`）：`_refresh_channel_system_prompt`
   改为先 `sync_skill_workspace`、再 `build_system_prompt(skill_dirs=…, exec_skills=…)`，
   提示词与磁盘由同一份结果生成。
4. **错误可行动**（`runtime/local_exec.py`）：`LOCAL_EXEC_WORKDIR_INVALID` 附「当前工作区
   可用目录」（最多 12 条、2 层、跳过隐藏/符号链接）+「省略 workdir 表示工作区根目录」。

### 1.2 P1 审批动词 UX（「确认」无效）

- `_APPROVE_COMMAND_VERBS` 增加「确认」「确定」；`_REJECT_COMMAND_VERBS` 增加「否决」。
- 新增 `parse_bare_approval_verb`：整句只有动词（可带 `/` 前缀与句末标点）才命中；
  `_resolve_bare_approval_command` 在**本通道唯一 pending** 时作用于该审批；多 pending
  回执列单号（`approval_needs_id`），0 条回执「当前没有待审批」（`approval_no_pending`）
  —— 三种情况都不再把动词当普通消息喂 LLM。授权口径未放松：仍走
  `resolve_approver` + 四眼 + TTL + 原子 `decide`。
- 回执文案同时列出「批准/同意/确认」。

### 1.3 P1 卡片可观测性

- 新增 `card_ineligible_reason`（`flag_off` / `no_pending_tool_calls` / `risk_gated`），
  `card_eligible` 复用它；`_send_approval_cards` 对三类 skip + `no_approver` 统一调用
  `WeComChannel.note_card_skip` → 落 `channel.log` 的 `approval_card_skipped` 事件。
- 通道 status 的 `approval_card` 增加 `last_card_skip_reason` / `last_card_skip_at` /
  `last_card_skip_approval_id`（Console 一眼可判「为什么不弹」）。

## 2. 证伪 before / after（同一份探针，两棵树）

探针：`scripts/probe_before_after.py`（纯本地，无 DB/网络/凭据）。before 树 =
`04a6bd6`（`git worktree add --detach … 04a6bd6`），after 树 = 本分支。

| 观测点 | before `04a6bd6` | after（本分支） |
|---|---|---|
| 纯文档技能 `skills/policy-qa/SKILL.md` 是否落盘 | **false** | **true** |
| `sync.skills` | `[]` | `["policy-qa"]` |
| hint 是否对「目录不存在」的纯文档技能宣称已落盘 | **true（虚假承诺）** | true（目录真实存在，承诺成立） |
| hint 是否标注纯文档技能无可执行脚本 | false | **true** |
| `workdir=skills/ghost` 错误附可用目录 | **false**（只有一句「不存在或不是目录」） | **true**（列出 `skills/demo` 等 + 省略规则） |
| `确认 12345678` 解析 | **null**（进 LLM） | **`[true, "12345678"]`** |
| `否决 12345678` 解析 | **null** | **`[false, "12345678"]`** |
| 裸动词解析器 / 唯一 pending 命中 | **不存在** | **存在且命中**（`hits_unique_pending=true`） |
| `flag_off` 是否落 channel.log | **`[]`** | **`[{event: approval_card_skipped, reason: flag_off}]`** |
| `last_card_skip_reason` | **缺失** | **`flag_off`** |

原始输出：`probe_before_04a6bd6.json` / `probe_after_fix.json`。

## 3. 新用例（31 例，全部走 PG 矩阵）

`tests/test_v135_skill_workdir_ux.py`：

- 技能物化：纯文档技能落盘 + `resolve_workdir` 可用 + manifest 收录（证伪 before：目录不存在）；
- hint 一致：只对真实落盘的技能说「已落盘」；物化失败（sha 不符）名字明确「未落盘」；
- 错误可行动：可用目录列表 + 「省略 workdir」；
- Runtime 收敛：`config_store` after apply 磁盘有 SKILL.md、prompt 宣称目录可解析；
- 动词：`确认/确定/否决 <id>`；旧词表证伪（monkeypatch 回旧集合 → `None`）；
- 裸动词：唯一 pending 批准/拒绝生效；多 pending → `approval_needs_id` 且不动审批；
  0 条 → `approval_no_pending` 且不喂 LLM；旧行为证伪（裸动词进 runner、审批仍 pending）；
- 卡片：四类 skip（flag_off/risk_gated/no_pending_tool_calls/no_approver）落日志 +
  status 字段；`card_ineligible_reason` 与 `card_eligible` 同源。

## 4. 回归与门禁

| 项 | 命令 | 结果 |
|---|---|---|
| 定向回归 | `scripts/test_matrix.sh postgres <16 个相关测试文件>` | **335 passed** |
| 全量 PG | `scripts/test_matrix.sh postgres -q` | **见 §4.1** |
| 契约 | `md5sum docs/contracts/openapi.json`（三副本） | 未改 schema/route → 无需重导 |
| 凭据 | `scripts/leak_check.py` | checked 14 files, **0 credential hits** |

### 4.1 全量 PG 数字

- 命令：`scripts/test_matrix.sh postgres -p no:cacheprovider -q`（PostgreSQL 16.x，每用例独立 schema）
- 结果：**2696 passed, 8 skipped, 0 failed in 1513.05s（25:13）**
- JUnit：`postgres_matrix.xml`（tests=2704, failures=0, errors=0, skipped=8）
- 定向回归：`directed_regression.xml`（335 passed / 0 failed）；新用例 `new_tests.xml`（31 passed）
- 明细：`postgres_matrix.log` / `matrix_counts.json`

契约三副本 md5（本分支 / 项目级 / 前端快照）：
`42d6b6dfa492eb8512bd6fcdd460cb0d`（与 v1.3.4 基线一致；本卡未改 schema/route，故无重导）。

## 5. 复现命令

```bash
cd <repo>
git worktree add --detach .worktrees/t_19a756c9_before 04a6bd6
PY=<backend>/.venv/bin/python
# before（基线）→ 修复前行为
$PY docs/evidence/v135_skill_workdir_ux/scripts/probe_before_after.py \
    .worktrees/t_19a756c9_before /tmp/probe_before
# after（本分支）
$PY docs/evidence/v135_skill_workdir_ux/scripts/probe_before_after.py \
    . /tmp/probe_after
# 新用例 + 定向回归
PYTHON=$PY scripts/test_matrix.sh postgres tests/test_v135_skill_workdir_ux.py
```

## 6. 工程日志

- 基线探针：修复前先在 `04a6bd6` 独立 worktree 跑 `probe_before_after.py`，确认三组
  before 值（SKILL.md 不落盘 / hint 虚假承诺 / 错误无目录 / 「确认」解析为 null /
  flag_off 无日志），再动代码。
- 修复顺序：skill_workspace（物化）→ profile_prompt（hint 参数化）→ config_store（顺序）
  → local_exec（错误可行动）→ wecom（动词/裸动词/卡片 skip）→ manager（status 字段）。
- 首次定向回归 105 passed；补 31 例新用例后定向 335 passed（16 个相关文件）。
- 全量 PG 单次跑完：2696 passed / 8 skipped / 0 failed（25:13）；凭据扫描 0 命中。
- 范围纪律：只改三处修复相关文件；未动 main、未 push；仅 add 本卡路径。
