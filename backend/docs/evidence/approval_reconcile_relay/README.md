# 审批模型调和收尾（接力 t_f9f1a353，前序 t_3e5fafae / t_e76b3a49 / t_259da1d1）

本卡是「统一审批模型」的收尾：前序把 R2/R3/R4 的审批语义（凭据绑定 + 规范化贯穿校验与
执行双侧 + 审批单范围授权）设计并落进 worktree，但预算耗尽，留下 3 处测试缺口与合并冲突。
本卡**不重做模型主体**，只做收尾、补证据、验全量。

## 1. 合并（前序未提交的冲突解）

分支 `approval-integrated`（基 `main@9380181`）合入 `t_259da1d1`（R3 MAJOR-N1 修复，
基 `main@93bee35`）。8 个冲突文件按 R4 语义解并提交为 merge commit：

| 冲突文件 | 解法 |
| --- | --- |
| `runtime/approvals.py` | 单入口 `canonical_calls()`：审批单条目统一规整成 `{name, call_id, arguments}`，`approved_calls`（dict）与 `authorized_calls`（列表）同源 |
| `runtime/service.py` | `_prepare` 先规范化再校验凭据，`authorized_calls` 只放审批单列出的调用；请求体 `write_authorized` 不再授予免审批 |
| `runtime/flash_runner.py` | 重放只认规范化形态（别名重放幂等） |
| `runtime/mcp_client.py` | main 三态 + R4 严格解析 |
| `runtime/channels/{runner_result,wecom}.py` | 回执双字段：`pending_tool_calls`（待审批）+ `executed_tool_calls`（已执行，移出待审批） |
| `mocks/mock_llm.py`, `tests/test_fr012_no_duplicate_write.py` | 语义对齐（R4 规范化） |

## 2. 收尾修复（本卡新增）

1. **FR-012 效果账本数值归一**（`runtime/effects.py`）：`_normalize_numbers()` 把整数值浮点
   （`_delay_seconds: 0.0`）按 `0` 记账，与 `approvals.canonical_call` 的指纹口径同源 ——
   否则审批重放（规范形态）与业务意图键（原始字面量）对同一份参数给出两种摘要，
   重复写判定失效。
2. **N2 测试补真凭据**（`tests/test_major_n2_risk_registry.py`）：`approved_tool_calls` 不再由
   请求体自证，改按生产口径 `issue_approval_credential(approval_id, approved)` 签发
   `approval_id + approval_credential`（R2 MAJOR-N1 的正确语义）。
3. **R4 待审批断言**（`tests/test_sec008_approval_call_binding.py`、
   `tests/test_skill_exec_b1_major_fixes.py`）：已真实执行的调用移出 `pending_tool_calls`、
   记入 `executed_tool_calls`（合并重放已执行调用只会重复执行）。
4. **`real_write_confirmed` 事实口径**（`runtime/service.py::_wrote_real_write`）：审批单里的
   调用在**模型调用之前**重放执行（审批=执行）。Provider 随后故障时这一次真实写已经落库，
   旧口径只看引擎 `succeeded` 会误报「没写」并**释放**确认凭据 → 重试可能再写一笔。
   现在以「已成功执行的写调用」为唯一事实源：写过就提交（一次性消费、回执如实），
   一次都没写成才释放可重试。
5. **DryRun/Compare 用例对齐调和后语义**（`tests/test_dryrun_b1_major_fixes.py`、
   `tests/test_dryrun_r2_minors.py`）：真实写改为走「`/v1/execute` 挂起 → 签凭据 → 带凭据
   重放/对比」，效果级断言不变（审批前 0 写、业务表计数、账本条目）。另加两例：
   `test_compare_commits_when_approved_write_already_executed`（重放已写 → 回执 true + 凭据
   一次性）、`test_compare_unknown_write_outcome_is_never_rewritten`（写结果未知 → 不重写成
   第二笔）。`mocks/mock_mcp.py` 新增 `tool_error_override`（工具级故障注入，默认空）。

## 3. 验证（junit 权威计数）

| 运行 | 命令要点 | 结果 |
| --- | --- | --- |
| **全量（最终）** | `pytest -o addopts="" --junitxml=full3.xml` | **1210 passed, 2 skipped, 0 failed**（1212 例，`full3.log`） |
| 全量（收尾前） | 同上，`full2.xml` | 1204 passed, 6 failed, 2 skipped（`full2.log`） |
| 全量基线（`main@9380181` 隔离 worktree） | 同命令，跑同 6 例 | **6 failed**，与上表**同一批 test id**（`baseline1.log`） |
| 6 例红修复后定向 | `test_db_schema.py` + 4 文件 | **41 passed**（`fix6.log`） |
| 审批/技能/DryRun/媒体定向（最终） | 16 个文件 | 见 `targeted_clean.log` |
| 审批核心定向（首轮） | 7 个文件 | 87 passed（`targeted1.log`） |
| DryRun 定向（修后） | 2 个文件 | 28 passed（`dryrun4.log`） |

**收尾前 6 例红**（本分支与 `main@9380181` 逐条一致，均非审批调和引入；已在 §3.1 一并修掉）：
`test_console_api.py::test_ready_reports_wal_and_schema`、
`test_db_schema.py::{test_head_adds_user_sessions_table,test_migration_0011_adds_canary_batches,test_migration_0009_expression_index_roundtrip}`、
`test_vision_secret_ref.py::test_execute_fails_closed_when_provider_ref_unresolved`、
`test_wecom_media_inbound.py::test_dual_provider_vision_endpoint_gets_its_own_secret`。

### 3.1 6 例基线红：根因与修复（本卡内完成）

| 失败 | 根因 | 修复 |
| --- | --- | --- |
| DB 4 例（`user_version == 9`） | `0011_canary_batches.py` 改名重挂到 0010 之后时漏改 `PRAGMA user_version`（写 9 / 降级 8）；`test_migration_0009_expression_index_roundtrip` 的 head 期望仍是 10 | PRAGMA 改 **11 / 降级 10**；该用例期望改 11 |
| `test_execute_fails_closed_when_provider_ref_unresolved` | 验收项只有测试没有实现（`git log -S` 全历史无 `SECRET_REF_UNRESOLVED`）：主模型 `api_key_ref` 未解析时拿**空密钥**出网，静默降级成无认证调用 | `_prepare`：**显式配置了 ref 且解析为空**（`SOURCE_NONE`）→ 400 `SECRET_REF_UNRESOLVED`（含 `ref`，不含明文）。未配置 ref 时仍按 PV-001 回落 `FA_PROVIDER_API_KEY`，两套口径不冲突 |
| `test_dual_provider_vision_endpoint_gets_its_own_secret` | `_prepare` 把主 Provider 的**异步 resolver**（`control_client.secret_resolver.resolve`，channel-only 运行时为 `None`）传给了 `prepare_media_input`，而 `_vision_provider` 走的是**同步查表** `resolve_api_key(ref, Mapping)` → 视觉 `api_key_ref` 永远解析不到 → 静默退化成「只发文字描述，0 次看图请求」 | 视觉路由改用 **Runtime 落盘的密钥表** `runtime_store.secret_values()`（Console CONFIG_FETCH → 0600 落盘）；主 Provider 仍用异步 resolver。凭证隔离不变（跨端点不继承主密钥） |

**存量库提示（DB）**：已跑过 0011 的 Console 库 `alembic_version=0011_canary_batches` 但
`PRAGMA user_version=9`。修迁移脚本只影响新库；存量库需运维执行一次
`PRAGMA user_version = 11`（`/ready` 回显的 `user_version` 会随之正确），或由 Console 侧
按 `alembic_version` 自检校正 —— 这条已写进本卡给 lead 的交接说明。

## 4. 契约与迁移

- `scripts/export_openapi.py` 导出的 Console 契约与仓库内 `docs/contracts/openapi.json`
  **逐字节一致**：四处副本 sha256 全为
  `8b3621754b9b48c488fcaf6aa0ee16fe65730fb3841e35fc4508e1c00c2163f5`
  （导出件 / 本分支仓库副本 / 项目级副本 / main 仓库副本）。
  项目级副本 `/opt/data/projects/flash-agent/docs/contracts/openapi.json` 原落后 123 行
  （CFG-008 灰度批次字段，基线即落后，未随该卡同步），本卡已按导出件同步，现完全一致。
- `alembic heads` → **单 head `0011_canary_batches`**。
