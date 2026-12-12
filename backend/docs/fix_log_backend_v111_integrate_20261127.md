# 工程日志：v1.1.1 后端三分支集成（集成 + 契约重导 + 矩阵复验）

- **卡片**：`t_fc42665a` [v1.1.1][INTEGRATE] 后端三分支集成+契约重导+矩阵
- **集成分支**：`v1.1.1/integrate`（基 main `b81a007`，**未 push**，main 未动）
- **代码 commit**：`06718d7`；**证据 commit**：本文件所在 commit
- **合入分支**：`v1.1.1/fix-be`@`ae2a8a3`、`v1.1.1/fix-d9`@`753d488`、
  `v1.1.1/fix-f3p0`@`028962f`（均基 `b81a007`）
- **工作区**：`git worktree` 隔离（`.worktrees/t_fc42665a`），主仓 checkout 未被打扰
- **改动面**（vs main）：98 文件 / +7678 / −192，其中本卡自己写的只有 4 个路径
  （`runtime/channels/wecom.py` 文档口径、`shared/protocols/channel_schema.py` 契约描述、
  `docs/contracts/openapi.json` 重导、新增 `tests/test_v111_integrate_d9_f3p0.py`）

## 1. 做了什么

```
git worktree add .worktrees/t_fc42665a -b v1.1.1/integrate main   # 基 b81a007
git merge --no-ff v1.1.1/fix-be    → 0ca4f85                      # D1/D1purge/D2/D3/D4
git merge --no-ff v1.1.1/fix-d9    → f826283                      # D9 空白名单放行所有
git merge --no-ff v1.1.1/fix-f3p0  → 22c5ccc                      # F3P0 文本审批 + approvers/TTL + failed 重试
scripts/export_openapi.py（两份副本）                               # 统一契约
PG 全量矩阵 + 定向回归 + 凭据扫描 + 证据包                          # 06718d7
```

三条 `merge-base --is-ancestor <branch> HEAD` 全 YES；特性逐项 witness 见
`docs/evidence/v111_integrate/feature_presence.log`（D1 列表/`:purge`、D2 `api_key_ref`、
D3 `FA_ALLOWED_ORIGINS`、D4 `restart: unless-stopped`、D9 `_allowed`+开放态告警、
F3P0 解析/路由/`failed` 重试、`approvers`/`approval_ttl_seconds`、统一契约四特性面）。

## 2. 交叉面处置（四处文件；**零文本冲突，一处语义冲突**）

| 文件 | fix-be 侧 | D9 侧 | F3P0 侧 | git 合并 | 语义核对 |
|---|---|---|---|---|---|
| `runtime/channels/wecom.py` | — | 删 fail-closed 拒收 + 空白名单放行 + 开放态 WARNING | 审批指令解析/路由/授权/TTL/failed 重试 | 自动合并 | ⚠️ **语义冲突 1 处，已修**（下 §2.1） |
| `shared/protocols/channel_schema.py` | — | `allowed_users` 描述改「留空=不限制用户」 | `approvers` + `approval_ttl_seconds` + 保存侧校验 | 自动合并 | ✅ 共存；F3P0 的 ∩ 校验已自带「`allowed_users` 留空时不交叉校验」分支（与 D9 一致），补契约描述使其显式 |
| `console/api/schemas.py` | `RuntimePurgeOut` | — | `ChannelApprovalOut` 五个审批字段 | 自动合并 | ✅ 两处改动落在不同类，无覆盖 |
| `tests/test_wecom_runtime_wiring.py` | — | 空白名单用例由「拒绝+回执」改为「放行+runner 被调」 | `approvers`/`approval_ttl_seconds` 纳入契约键集断言 | 自动合并 | ✅ 两侧用例共存（39 passed） |

### 2.1 唯一的真冲突：被 D9 推翻的安全前提（文档 ≠ 代码）

`resolve_approver()` 的 docstring 原写：

> 未配置 `approvers` → 回落 `allowed_users` …… 这不是「任何人可批」：白名单为空时
> 入站消息在更早的 `_allowed` 就被 fail-closed 拒绝，根本走不到这里。

D9 之后这句话**是假的**：空白名单 = 放行所有入站 → 审批指令真的会走到这里。
代码行为仍然安全（两者的白名单集合都是空 → `user_id not in allowed` → `NOT_APPROVER`），
所以**没有任何授权被放松**，但「文档声称的前提不成立」会让下一次改动（比如有人为了让
空白名单下企微审批"可用"而把回落改成放行所有人）踩空。

**口径决策（本卡落定，并用用例固化）**：**开放入站 ≠ 开放审批权**。

- `allowed_users=[]` + `approvers=[]` → 企微内**没有**审批人：审批指令回执
  `审批指令未执行：你不在本通道审批人名单内 … 或到 Console 审批页处理`，审批项保持
  `pending`，指令**不进 LLM**（不会让 agent "自己批"）。
- `allowed_users=[]` + `approvers=["boss=bob"]` → 只有 boss 能批，drop-in 可用。
  开放白名单下保存侧不做 `approvers ∩ allowed_users` 交叉校验（否则 D9 的默认配置
  根本配不出审批人）。
- `allowed_users` 非空 → 语义与 D9 前一致（仅白名单，且 approver 必须 ⊆ 白名单）。

代码改动仅两处**描述性**（`wecom.py::resolve_approver` docstring、
`channel_schema.py::approvers` 契约描述），行为由测试锁定，无逻辑分支改动。

### 2.2 交集零用例（覆盖缺口，已补）

D9 的 9 条用例全部不配 `approvers`；F3P0 的 52 条用例全部配了非空 `allowed_users`。
即「D9 与 F3P0 同时生效」在合并前**一条用例都没有**。新增
`tests/test_v111_integrate_d9_f3p0.py`（7 例）：

1. 开放白名单 + `approvers` → 文本「批准 <id>」真落库/真执行，指令不进 LLM，
   `decided_via=wecom_command`、`decided_by` 用映射到的 Console 用户名；
2. 开放白名单（含空白条目）→ 多个不同 userid 的普通消息都进 runner（D9 不回退）；
3. 开放白名单 + 无 `approvers` → 指令 `approval_denied/NOT_APPROVER`、审批仍 pending、
   回执含 Console 恢复路径；
4. 开放白名单 + 配了 approvers → 名单外指令被拒且**不污染**审批项，随后审批人仍可批成功；
5. **failed 重试**在开放白名单下仍可重试、只执行一次、审计 `decided_actor`/
   `decision_msg_id` 不被重试覆盖（F3P0 R1 MAJOR-1 不被 D9 打回）；
6. 保存侧「空白名单 + approvers」不被 ∩ 校验误杀（空白条目丢弃、条目规范化、TTL 默认 900）；
7. 保存侧非空白名单仍拒绝名单外 approver（F3P0 MINOR-4 不回退）。

入口顺序复核：`handle()` = `_allowed`（鉴权）→ 去重 → 媒体 → `parse_approval_command`
（指令路由）→ 关键词兜底 → runner。审批指令**不会绕过**入站鉴权，非审批人指令不会被喂给 LLM。

## 3. 统一契约重导

`scripts/export_openapi.py --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json`
→ 两份各 **109 paths**，`cmp` 逐字节一致，`test_openapi_contract_sync` 两条参数化用例
**2 passed**（`docs/evidence/v111_integrate/contract_sync.log`）。

这同时兑现了 F3P0-fix 的 MINOR-6（项目级共享契约副本「由合并/发布流程统一重导」）：
F3P0 的 33 个叶子（`approvers`/`approval_ttl_seconds`/`expires_at`/`decided_via`/
`decided_actor`/`decided_by_verified`…）与 D9 的 `allowed_users` 描述改写、fix-be 的
`include_revoked`/`:purge`/`RuntimePurgeOut` 现在在**同一份**契约里，不再互相覆盖。

## 4. 验证（全部亲跑，数字取自日志/XML）

| 项 | 命令 | 结果 |
|---|---|---|
| PG 全量矩阵 | `FA_TEST_DB_DIALECT=postgres scripts/test_matrix.sh postgres` | **1566 passed, 8 skipped, 0 failed**, 936.95s（`pg_matrix.log`；XML 汇总 total=1574/failed=0/skipped=8） |
| 基线对照 | main `b81a007` | 1483 collected / 1475 passed / 8 skipped / 0 failed → **+91 用例、0 failed** |
| 合并后 wecom 面 | D9+F3P0+接线+通道 5 文件 | **120 passed**（`targeted_wecom_after_merge.log`） |
| D1/D2/D9/F3P0 定向 | 12 文件（含契约同步、cm003 过滤、审计键集） | **121 passed**（`targeted_regression.log`） |
| 新增交叉用例 | `tests/test_v111_integrate_d9_f3p0.py` | **7 passed**（`integrate_new_cases.log`） |
| 契约同步 | `tests/test_openapi_contract_sync.py` | **2 passed**（`contract_sync.log`） |
| 凭据零泄漏 | `leak_check.py` 扫 101 文件/2.71 MB、7 个真实取值 | **hits: 0**（`credentials_scan.log`） |

## 5. 纪律与边界

- **未 push**、main 未动（`git rev-parse main` = `b81a007`）；主仓 checkout 保持在
  `v1.1.1/fix-be`（用 worktree 做集成，未切换/未 rebase 他人分支）。
- **前端零改动**：只写后端仓库 + 项目级 `docs/contracts/openapi.json`（契约重导的必需产物）。
- 提交只 `git add --` 本卡 4 个路径（分两次：代码 `06718d7`、证据本提交）；
  未使用 `add -A`/`commit -a`。
- `var/` 为本机运行产物（不入库）；未在宿主机起容器，无临时容器需清理。
- 遗留（明确不属于本卡）：审批人**身份核验**（Console 账号存在性/active/`channels:write`）、
  开放白名单下的审批人配置引导 —— v1.2 F3 P1；本卡只把交界口径写成代码+用例+契约。
