# DryRun / Compare 审查 R2 修复记录（BLOCKER-R2-1 + 6 MINOR）

- **卡号**：`t_81d4ed70`
- **修复分支**：`t_0a2250d0`（基线 `c3edbaa`，本卡提交见 git log）
- **审查报告**：`docs/code_review_report_dryrun_r2.md`（approved=false：1 BLOCKER / 0 MAJOR / 6 MINOR / 5 INFO）
- **R1 报告**：`docs/code_review_report_dryrun_r1.md`（3 MAJOR 已在 `454f6ef` 闭合，本卡未回退）
- **日期**：2026-11-24

## 一、BLOCKER-R2-1：缺注解 ≠ 只读（三态证据 + 唯一投票源）

**缺陷**：`runtime/mcp_client.py` 用
`meta.get("read_only", annotations.get("readOnlyHint", True))` 取只读性 —— MCP 规范里
注解是**可选 hint**，服务端不给注解时缺省值 `True` 直接把「没表态」变成「只读证据」。
后果：Dry Run 在无注解 MCP 上**真实写业务系统**，回执仍写
`side_effects=suppressed / real_read_calls=1 / unverified_tools=[]`；同一根因让该工具
不进效果账本（`write_names` 只含注解说写的工具），同参数两次 → 2 笔真实写（FR-012 失效）。

**修法**（保住"白名单直通"方向，只修输入污染）：

| 位置 | 改动 |
|---|---|
| `runtime/mcp_client.py::read_only_hint` | 新增**三态**归一：`True`/`False`/`None`（没表态）。乱填的注解值一律 `None`（fail-closed）。`_meta.read_only` / `_meta.readOnlyHint` / `annotations.readOnlyHint` / `annotations.read_only` 依次取第一个有效表态。 |
| `runtime/mcp_client.py::list_tools` | `read_only = bool(evidence) if evidence is not None else False`，并把 `read_only_evidence=evidence` 传给 `ToolSpec`。 |
| `runtime/types.py::ToolSpec` | 新增 `read_only_evidence: bool \| None`（`None` = 没表态，**不投票**）；`read_only=True` 只是 Schema 渲染兜底值，不再是证据。 |
| `runtime/tool_runtime.py::classify_tool_semantics` | `discovered`/`builtin` 按 `read_only_evidence` 投票，`None` 跳过（缺席不是证据）；老式替身对象（无该属性）退回按 `read_only` 投票，保持向后兼容。 |
| `runtime/local_tools.py::LocalTool.to_spec` | 内置注册表**总是明确表态**，`read_only_evidence=bool(read_only)`。 |
| `runtime/test_executor.py` | 测试中心同口径：只有 `semantics.read_only` 的工具装配真实 MCP handler；`write_surface = semantics.blocked` 决定 mock/账本。旧实现拿 `spec.read_only`（payload 缺省 True）决定是否真实出网 —— 同一条 fail-open。 |

**改后效果矩阵**（`tests/test_dryrun_b1_major_fixes.py` 逐格覆盖）：

| MCP 注解 | 调用方声明 | 判定 | Dry Run 行为 |
|---|---|---|---|
| 缺 | 缺（**A1 回归**） | `unverified` | mock，0 出网 / 0 业务写 / 账本空 |
| 写 | 只读（冲突，R1 用例） | `write` | mock |
| 写 | 写 | `write` | mock |
| 只读 | 只读 | `read_only` | 真实执行 |
| 缺 | 只读（**单方证据**） | `read_only` | 真实执行（G-16 的另一半） |
| 只读 | 缺 | `read_only` | 真实执行 |
| 乱填（`"maybe"`） | 缺 | `unverified` | mock |

**Mock 支撑**：`mocks/mock_mcp.py` 新增 `extra_tools` / `extra_writes`（默认空，不改既有
工具目录）——测试可注入一个**完全没有 `_meta`/`annotations`** 的写工具 `archive_case`，
它自带业务写计数，用来做"0 真实写"的效果级断言。

## 二、6 条 MINOR

### N1 文档声称「账本也用 blocked 集合」，实现只取 `write_names`
`runtime/service.py::_prepare` 改成 `write_tools=protected_names`（= `write ∪ unverified`），
Dry Run 下也传同一集合（写调用在更外层 `DryRunToolExecutor` 就被 mock，到不了账本）。
效果级用例：`test_unannotated_write_tool_is_guarded_by_effect_ledger`
（无注解写工具首次 1 笔 + 账本 1 条；同会话同参数再来一次 → 仍是 1 笔）。
`runtime/dry_run.py` 模块文档同步改成"账本写集合与 `blocked` 同口径"。

### N2 确认凭据在执行前被消费，失败无法重试，回执却写 `real_write_confirmed=true`
`runtime/confirmations.py` 把一次性消费拆成 **预留 → 提交 / 释放**：

- `reserve()`：校验动作/摘要/token/未过期/已二次确认 → `reserved`；
- `commit()`：执行成功后 → `consumed`（一次性生效）；
- `release()`：执行失败 → 回 `confirmed`（**同一凭据可重试**，直到 TTL）；
- `consume()` 保留为「reserve + commit」兼容入口；
- `_check_alive` 对 `reserved` 报 `CONFIRMATION_IN_PROGRESS`（并发重放不会写成第二笔）；
  **过期判定排在 reserved 之前** —— 进程被杀留下的 reserved 记录到 TTL 必须能解开，
  否则凭据永久卡死。

`runtime/service.py::_compare`：`reserve` → 执行 → 成功且**至少一个引擎成功发出过写调用**
才 `commit`，否则 `release`；`real_write_confirmed` 改为"已消费且至少一次写成功"。
用例：`test_compare_releases_credential_when_provider_fails_and_retry_works`
（provider 500 → `real_write_confirmed=false`、凭据仍是 `confirmed`、同凭据重试成功写 1 笔、
之后才是 409 `CONFIRMATION_ALREADY_USED`）。

### N3 `ConfirmationStore` 无上限 / 无清理 / 无限流
- `FA_CONFIRMATION_MAX_ENTRIES`（默认 500）：超限时**只淘汰终态**（consumed/expired），
  pending/confirmed/reserved 永不清理（清掉只会让运行中的确认凭空失效）；
- `FA_CONFIRMATION_RETENTION_SECONDS`（默认 3600）：终态记录超过保留时长即淘汰；
- `FA_CONFIRMATION_CREATE_LIMIT` / `FA_CONFIRMATION_CREATE_WINDOW_SECONDS`（默认 60/60s）：
  滑动窗口签发限流 → 429 `CONFIRMATION_RATE_LIMITED`（`create` 的存储层拒绝已映射成
  HTTP 状态码，不再 500）。
用例：`test_confirmation_store_prunes_terminal_entries` / `..._by_retention` / `..._rate_limits_issuance`。

### N4 确认端点的守卫口径与 execute/compare 不一致
`runtime/service.py` 新增 `_require_accepting_requests()`（启动校验 + 排空），四个入口
（`/v1/execute`、`/v1/compare`、`/v1/compare/confirmation`、`.../confirm`）同一口径。
用例：`test_confirmation_endpoints_reject_while_draining`（排空期签发/确认均 503，恢复后可用）。

### N5 `compare_intent` 粒度不含工具参数/执行面开关
摘要新增：`tools_sha256`（含 `parameters`/`description` 的规范化摘要）、
`write_enabled`、`write_authorized`、`approved_tool_calls_sha256`、`max_model_calls`、
`max_tool_rounds`。用例：`test_compare_intent_binds_tool_parameters` /
`..._binds_execution_surface` / 端到端 `test_compare_intent_mismatch_on_tool_parameters`
（换参数定义 → 403 `CONFIRMATION_INTENT_MISMATCH` 且 0 写）。

### N6 业务意图去重把"合法重复写"永久静默回放（口径可显式声明）
**默认口径不变**（同会话同参数 = 同一意图，FR-012 不被削弱），新增两个显式开关：

- `ToolSpec.idempotency_fields`（payload 同名字段，字符串列表）：只用这些参数做意图摘要，
  忽略易变字段（时间戳/请求 id）。缺省/`None` = 全部参数；
- `ToolSpec.dedupe`（payload `dedupe=false`）：该工具的重复调用**不合并**（账本键带
  `call id`），但账本照记 —— 崩溃/超时的 `EFFECT_OUTCOME_UNKNOWN` 保护不丢；
- `EffectLedger.dedupe_ttl_seconds` 合并窗口（`FA_EFFECT_DEDUPE_TTL_SECONDS`，默认 0 =
  不设上限）：设正数后窗口外的**成功**条目不再回放，避免"隔很久再说一次同样的话要再建一单"
  被永久静默回放；started/unknown 永远不回放也不淘汰。

用例：`test_business_intent_key_supports_field_subset` / `test_guard_dedupe_false_allows_repeat_write` /
`test_guard_default_dedupe_still_replays` / `test_guard_dedupe_window_expires`。

> 口径仍需**产品签认**：默认值选择了"宁合并、不双写"，本次只把开关与窗口落地并记录，
> 没有替产品改默认语义。

## 三、证据（本卡亲跑，非采信自报）

```bash
WT=/opt/data/projects/flash-agent/backend/.worktrees/t_0a2250d0
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
cd $WT && PYTHONPATH=$PWD $PY -m pytest -o addopts="" -p no:cacheprovider \
  --junitxml=/tmp/t81-junit.xml          # 全量，输出重定向后只读 tail
```

- 全量：**940 collected / 930 passed / 8 failed / 2 skipped**（427s，exit 1 只因 8 条基线）。
- 8 条失败与基线 `f39a4a3`（独立 worktree `wt-t81d4ed70-base`）**逐行一致**，集合相等
  （`BASE ⊆ FULL` 且 `FULL ⊆ BASE`，无新增红）：
  `test_bug_r3_001`(1) / `test_m08_m11_contract`(1) / `test_rt001_startup_schema`(5) /
  `test_wecom_runtime_wiring`(1)。
- 2 条 skip 均为既有环境 skip：`test_fs_guard::test_f_type_read_is_unsigned`、
  `test_openapi_contract_sync::...[/opt/data/projects/flash-agent/backend/docs/contracts/openapi.json]`
  （隔离 worktree 里项目级契约副本路径不存在；本卡未改 Console 路由，无需重导）。
- 新增/改动用例：`tests/test_dryrun_b1_major_fixes.py`（+3 效果级 B1-R2 回归，共 11）、
  `tests/test_dryrun_r2_minors.py`（新文件 15 例，覆盖 N2–N6）。
- 相关面回归全绿：`tests/test_fr013_*`、`test_fr012_no_duplicate_write`、`test_effects_and_complex`、
  `test_mocks`、`test_aud006_mcp_discovery`、`test_audit_tool_chain_approval`（共 53+95 例）。

## 四、与主要同源文件的关系

- `runtime/dry_run.py` 的"四条不可退让语义"未变（本卡只是让它**成立**）；
- 风险级审批闸门（`runtime/approvals.py`）未改：无证据工具本来就被推成 `business_write`；
- 通道工具链（`runtime/channel_tools.py`）沿用 `spec.read_only`，因 discovery 现在
  fail-closed（无注解 → `read_only=False`），通道会把无注解工具当写工具声明，口径自动一致。
