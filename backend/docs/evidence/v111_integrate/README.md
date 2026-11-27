# v1.1.1 后端三分支集成证据包（v1.1.1/integrate）

**集成基线**：main `b81a007`　**集成分支**：`v1.1.1/integrate`（HEAD 以 `git rev-parse v1.1.1/integrate` 为准）
**代码提交**：`06718d7`（D9×F3P0 交界口径 + 交叉用例 + 统一契约重导）
**证据提交**：`8edc6fa`（本证据包 + 工程日志）、`7fd0317`（最终 HEAD 复验，56 passed）

> 本卡**只准备集成分支**：未 push、main 仍停在 `b81a007`、前端零改动（见 §7）。

## 1. 合并（--no-ff 顺序合并，三个分支特性全在）

| 顺序 | 分支 | 分支 HEAD | 合并提交 |
|---|---|---|---|
| 1 | `v1.1.1/fix-be` | `ae2a8a3` | `0ca4f85` |
| 2 | `v1.1.1/fix-d9` | `753d488` | `f826283` |
| 3 | `v1.1.1/fix-f3p0` | `028962f` | `22c5ccc` |

`git merge-base --is-ancestor <branch> HEAD` 三条全 YES；合并图见 `merge_graph.log`。
特性在场逐项 witness（文件:行号）见 `feature_presence.log`。

## 2. 冲突解决说明（诚实记录：**零文本冲突，一处语义冲突**）

三个分支都基 `b81a007`，`git merge` 对四处交叉文件**没有产生文本冲突**
（git 自动合并成功），但**自动合并成功 ≠ 语义正确**。核对后发现：

1. **一处被推翻的语义前提（真冲突，已修）**
   `runtime/channels/wecom.py::resolve_approver` 的 docstring 把「白名单为空 → 入站
   在 `_allowed` 就被 fail-closed 拒 → 走不到审批判定」当作「空白名单 ≠ 任何人可批」
   的安全依据。D9 把空白名单改成**放行所有入站**，这条依据与合并后的代码**直接矛盾**
   （文档骗人比没文档更危险）。
   代码行为本身已 fail-closed（`allowed_users` 与 `approvers` 都为空 → `NOT_APPROVER`），
   因此**不放松任何授权**，只把口径写实并固化：
   **开放入站 ≠ 开放审批权** —— 任何入站者可触发任务，但审批要么由显式 `approvers`
   授权的人做，要么回 Console 审批页；绝不允许「开放白名单 = 谁能都给自己批」。
   同步更新 `shared/protocols/channel_schema.py::approvers` 的契约描述（随
   `x-channel-settings-contract` 进入两份 openapi）。
2. **交集零用例（覆盖缺口，已补）**
   D9 与 F3P0 各自绿的用例从未同时打开两个特性：D9 用例全部不配 approvers，F3P0 用例
   全部配了非空 `allowed_users`。新增 `tests/test_v111_integrate_d9_f3p0.py`（7 例）锁住：
   开放白名单 + 配置 approvers → 企微文本审批照常执行；开放白名单 + 无 approvers →
   指令拒绝且审批保持 pending（回执给出 Console 恢复路径）；非审批人拒绝后审批人仍可批；
   **failed 重试**在开放白名单下依旧可执行（且审计不串台）；保存侧
   「空白名单 + approvers」不被 ∩ 校验误杀、非空白名单仍拒绝名单外 approver。
3. 合并后的入口顺序是**先鉴权后指令路由**（`handle()`：`_allowed` → 去重 → 媒体 →
   `parse_approval_command`）：审批指令不会绕过入站鉴权，非审批人的指令也不会被喂给 LLM。

## 3. 统一契约重导

```
python scripts/export_openapi.py --output ../../docs/contracts/openapi.json \
                                 --repo-output docs/contracts/openapi.json
wrote .../docs/contracts/openapi.json (109 paths)
wrote .../flash-agent-backend/docs/contracts/openapi.json (109 paths)
```

- 两份副本逐字节一致（`cmp` 通过）；
- `test_openapi_contract_sync.py` 两份副本 parametrize **2 passed**（`contract_sync.log`）；
- 统一契约同时含四条特性面：`/api/v1/runtimes` 的 `include_revoked` 查询参数、
  `/api/v1/runtimes/{runtime_id}:purge`、`RuntimePurgeOut`、
  `ChannelApprovalOut.{expires_at, decided_via, decided_actor, decided_by_verified}`、
  `x-channel-settings-contract` 里的 `approvers` / `approval_ttl_seconds` /
  `allowed_users`「留空 = 不限制用户（允许所有人入站）」描述。

## 4. PG 全量矩阵（亲跑）

```
FA_TEST_DB_DIALECT=postgres scripts/test_matrix.sh postgres
1566 passed, 8 skipped, 1 warning in 936.95s (0:15:36)   exit=0
```

`postgres_matrix.xml` 汇总：`total_testcases=1574 / failed=0 / skipped=8`
（`matrix_by_file.txt`）。基线对照：main `b81a007` 为 1483 collected / 1475 passed /
8 skipped / 0 failed → 集成后 **+91 用例，0 failed**。
按文件的本卡相关用例数（节选）：D1/D2 `test_v111_d1_d2_fixes` 10、D1b 列表 6、
D3/D4 compose 7、D9 开放白名单 9、F3P0 文本审批 32、F3P0 failed 重试 20、
集成交叉 7、wecom 接线 39。

## 5. 定向回归

| 组 | 命令（节选） | 结果 |
|---|---|---|
| 合并后 wecom 面（D9 + F3P0 + 接线 + 通道） | `tests/test_fix_d9_open_whitelist.py test_v111_f3p0_wecom_text_approval.py test_v111_f3p0_fix_r1_failed_retry.py test_wecom_runtime_wiring.py test_wecom_channel.py` | **120 passed**（`targeted_wecom_after_merge.log`） |
| D1/D2/D9/F3P0 关键用例 + 契约 + 接线 + 新增交叉 | 12 个文件见 `targeted_regression.log` | **121 passed** |
| 新增交叉用例单跑 | `tests/test_v111_integrate_d9_f3p0.py` | **7 passed**（`integrate_new_cases.log`） |

## 6. 凭据零泄漏

`docs/evidence/v111_f3p0/scripts/leak_check.py` 用 `secret/*.env` 的 7 个真实取值逐字节
扫描本卡改动面（`b81a007..HEAD` 全部改动文件）+ 三份运行日志：

```
scanned: 101 files / 2713313 bytes; secrets checked: 7; hits: 0
```

## 7. 边界与后续

- **未 push**：`main` 仍为 `b81a007`；集成分支待 lead 核验后推送。
- **前端零改动**：本卡只写后端仓库 + 项目级 `docs/contracts/openapi.json`（前端据此生成
  类型，属契约重导的必需产物，未触碰任何前端源码）。
- `var/` 为本地运行产物（未纳入提交，含矩阵 xml/log 的原始副本）。
- 遗留：本卡只做 P0 交叉收口；**审批人身份核验**（Console 账号存在性/active/
  `channels:write`）与「开放白名单下的审批人最小配置引导」属 v1.2 F3 P1。
