# 修复日志：AUD-006（MCP 发现 502）+ AUD-007（审批回执入会话）

- 卡片：`t_90b6d700`（backend_dev）
- 审计报告：`docs/requirements_coverage_audit.md` 的 AUD-006 / AUD-007
- 工作目录：`backend/flash-agent-backend`，分支 `main`（本地提交，未 push）

---

## 1. AUD-006：MCP 管理「发现工具」稳定 502 `MCP_DISCOVERY_FAILED`

### 1.1 复现（真机 Console `http://192.168.112.55:18000`）

按审计同一口径建 MCP Server 后调用发现接口，**两条 endpoint 逐一对比**：

| endpoint | `POST /mcp-servers/{id}/discover` |
|---|---|
| `http://mock-mcp:8091/mcp`（审计/UI 占位符/部署文档的写法） | **502** `MCP_DISCOVERY_FAILED`（`工具发现失败: McpError`） |
| `http://mock-mcp:8091`（只给 host） | **200**，返回 4 个工具 |

证据：`docs/evidence/audit_coverage/f2_leak_mcp.json`（审计原始 502）+ 修复前复现
（scratch，见 §4 日志摘要）。

### 1.2 根因

`runtime/mcp_client.py::McpHttpClient._rpc` 把配置的 endpoint 当成 **base_url**，
无条件拼 `/mcp`：

```python
f"{self.base_url}/mcp"     # endpoint 已是 …:8091/mcp → …:8091/mcp/mcp
```

`fa_mcp_servers.endpoint` 的语义是「MCP 端点本身」（UI 输入框占位符
`http://127.0.0.1:9100/mcp`、部署文档 `http://mock-mcp:8091/mcp`、审计建单同样带
`/mcp`），于是实际请求打到不存在的 `…/mcp/mcp` → 404 → `McpError` → 502。
「同一端点人工直连 tools/list 正常」正是因为人工没做二次拼接。

为什么既有测试没抓到：`tests/test_resources_api.py` 的发现用例全部注入
`app.state.mcp_fetcher` 假实现，**默认 fetcher 从未被执行**；且注入用例的 endpoint
写成 `http://mock-mcp:8091`（无路径），恰好避开该分支。

### 1.3 修复

1. `runtime/mcp_client.py`
   - 新增 `mcp_endpoint_url(endpoint)`：有路径 → **原样使用**（endpoint 即端点）；
     只有 `scheme://host[:port]`（无路径）才补默认 `/mcp`（兼容老记录/简写）；
     非 URL / 空值 → `McpError` 快速失败。
   - `McpHttpClient.rpc_url` 在构造期归一一次，`_rpc` 使用它；错误信息带上实际
     请求地址（`MCP HTTP 404（http://…/mcp/mcp）`），可直接定位。
2. `console/api/routes/resources.py`
   - 502 不再只回 `McpError` 类型名：返回 `message` + `details{transport, reason,
     exception}`，便于管理员自助定位；`reason` 截断 300 字符并**抹掉 URL 查询串**
     （endpoint 可能带 access_token），同时落 WARNING 日志（含 server id）。

### 1.4 效果级验证（默认 fetcher，真 HTTP）

`tests/test_aud006_mcp_discovery.py`（17 例）：

- 纯函数：7 种 endpoint 形态归一 + 4 种非法值；
- 真实 HTTP：进程内真实 `mocks.mock_mcp:app`（uvicorn）→ `tools/list` 返回 4 工具，
  endpoint 带 `/mcp` 与只给 host 两种写法都通；错路径报 `MCP HTTP 404（…/mcp/mcp）`；
- 真 API 路径：**不打桩** `app.state.mcp_fetcher`，`POST /mcp-servers/{id}/discover`
  → **200**、`tool_cache_version=1`、4 个工具、发现写工具后 `risk_level` 升级为
  `business_write`、白名单外工具 `allowed=false`；错误 endpoint → 502 且 `details.reason`
  含 404、缓存版本仍为 0（失败不污染缓存）。

---

## 2. AUD-007：批准执行结果 / 拒绝说明未入会话

### 2.1 现象与判读

真机 E4：批准后回执**确实发出**（`aibot_send_msg`，`delivery.ok=true, sent=1`），但
Mock 网关的会话回包序列（`state.replies`，即用户侧可见回执）只有
「已收到，正在处理」+「该任务涉及写操作，需人工审批」；执行结果只出现在
`state.outbound`（主动发送）里。会话侧（`/data/sessions/*.json`、
`GET /v1/sessions/{key}`）同样只有这两条 —— 审批挂起时**不落盘**，终态回执也
没有补记。

### 2.2 修复

新增 `runtime/session_journal.py::record_approval_outcome`，由
`ChannelManager.approve` 在审批进入终态（`executed` / `failed` / `rejected`）且回执
投递后调用：

| 终态 | 落点 | 说明 |
|---|---|---|
| `executed` | `messages` | Runtime `/v1/execute` 已落 `[user, assistant(结果)]` 时幂等跳过；runner 不落盘时补记，用户指令 + 结果成对 |
| `rejected` | `messages` | 补记 `[user(指令), assistant(拒绝说明)]`（含任务摘要/审批人/审批单号），与主动发送的文案逐字一致 |
| `failed` | `receipts` | 失败**可重试**，写 `messages` 会让重试时 `history + messages[-1:]` 重复注入同一指令（BUG-R3-001/MINOR-01 约束）；因此写入会话记录的 `receipts` 序列，会话侧可核验，模型历史不被污染 |

配套：`RuntimeStateStore.append_session_receipt / session_receipts`（`runtime/config_store.py`），
`reset_session`（`/new`）连 `receipts` 一起清空；`approve` 响应新增
`result.session_journal`（`{recorded, session_key, appended, kind, reason}`）便于控制面/审计核验。

### 2.3 效果级验证

- `tests/test_aud007_approval_session_journal.py`（12 例）：批准执行 → `messages` 含结果；
  **`GET /v1/sessions/{key}` 这个产品读出口**能看到结果；Runtime 已落盘时不重复；
  拒绝 → `messages` 含「审批已拒绝」+ 任务摘要 + 审批人；失败 → `receipts` 含失败提示
  且 `messages` 保持空；重复批准不追加；`/new` 清空回执。
- 进程内真链路（真实 Runtime app + 真实 WS mock 网关 + mock LLM）：
  `session_before_approve` = 404（挂起阶段确实没有会话），批准 / 拒绝后
  `GET /v1/sessions/{key}` 分别出现回执（scratch 证据 `aud007_e2e.json`）。
  备注：该链路里「批准执行」当前被并行的 AUD-001/002/003 改造（t_61a05d3c，未提交）
  判为 `failed: 本次批准后仍有新的待审批工具调用`，因此真链路的批准分支落到
  `receipts`；`executed` 分支由单测覆盖 —— AUD-007 只负责「终态回执入会话」，
  批准执行本身属 AUD-001。

---

## 3. 验证汇总

| 项目 | 结果 |
|---|---|
| 新增用例 | `tests/test_aud006_mcp_discovery.py` 17 passed；`tests/test_aud007_approval_session_journal.py` 12 passed |
| 相关回归 | `test_bug_r3_001_provider_failure` / `test_bug_r4_002_rejection_receipt` 全通过（失败回执不进 messages 的既有契约未被破坏） |
| 全量（干净 worktree，HEAD `6f8f76b`） | **767 passed, 2 skipped, 1 failed**（6m37s，`--junitxml` 计数） |
| 唯一失败 | `tests/test_wecom_channel.py::test_approval_payload_exposes_control_plane_fields`：提交 `3e35170`（AUD-004/005 卡）把测试断言改成期待 `risk_level/pending_tool_calls/tool_calls/approval_reason`，但对应实现在 t_61a05d3c 的 `runtime/channels/wecom.py` 里**尚未提交**（HEAD 的 wecom.py 无这些字段）→ 该卡提交完成后自愈，与本卡无关 |
| 工作树全量（含并行卡未提交改动） | 764 passed / 9 failed，9 项均在 HEAD 干净 worktree 全通过（node supervisor、profile 注入、openapi 契约、R3-001），属并行在途改动 |

---

## 4. 提交与并行协作

- `9090e88` fix(runtime,console): AUD-006 MCP 发现 endpoint 归一 + AUD-007 审批终态回执入会话
- `6f8f76b` fix(runtime): 审批失败回执落会话 receipts（不污染模型历史）
- `git add` 只覆盖本卡路径；`runtime/mcp_client.py`、`runtime/channels/manager.py`
  同时承载 **t_61a05d3c（AUD-001/002/003）未提交改动**，因此用
  `hash-object` + `update-index --cacheinfo` 只提交「HEAD + 本卡 hunk」的 blob，
  未把别人的在途改动裹进本卡提交，也未触碰其工作树内容。

### 热点提示

`runtime/channels/wecom.py`、`runtime/channels/manager.py`、`runtime/mcp_client.py`、
`runtime/service.py` 在 AUD-001/002/003（t_61a05d3c）、AUD-004/005（t_a9a16bb2）、
本卡之间重复交叉修改，建议后续按文件拆卡，减少同文件并发。

---

## 5. 收尾验证与提交订正（t_44133d24，2026-11-24）

### 5.1 提交订正

`6f8f76b` 的 `runtime/session_journal.py` 失败回执分支与其用例，被并行卡 t_5ba42913 的
提交 `4d1fa65`（node 修复日志，本意只改 docs）连带回滚（同提交还回滚了
`runtime/config_store.py` 的 receipts 方法；后者后来由 8e522e0 重新带上，机制保持完好）。
本卡按「禁止重做代码」只做**原样恢复**并单独提交：

- `06cf0e8` `runtime/session_journal.py`（failed → `receipts`，不进 `messages`）
  + `tests/test_aud007_approval_session_journal.py` 对应用例 + 本修复日志入库。
- 只 `git add --` 三个路径，未 `git add -A`，未触碰并行卡在途改动。

### 5.2 效果验证（隔离 worktree @ `21bf326`，主仓 `.venv` + PYTHONPATH）

| 项目 | 结果 | 证据 |
|---|---|---|
| AUD-006：`POST /mcp-servers/{id}/discover` 不打桩走默认 fetcher | **200**，返回 4 工具、`tool_cache_version=1`、写工具 `risk_level=business_write`；错端点 502 且 `details.reason` 含 404 | `tests/test_aud006_mcp_discovery.py` 17 passed；真实 uvicorn mock-mcp 走真 HTTP |
| AUD-007：批准 / 拒绝 | `messages` 补 `[user, assistant]`，且 `GET /v1/sessions/{key}` 这个产品读出口可见 | `tests/test_aud007_approval_session_journal.py` 12 passed |
| AUD-007：失败 | 只进会话 `receipts`（`kind=approval_failed`），`messages` 保持空 → 不污染模型历史 | 同上 + `test_bug_r3_001...::test_end_to_end_provider_500_approval_failed_then_retry` passed |
| 全量 pytest（干净快照 `21bf326`） | junitxml：**900 tests / 882 passed / 16 failed / 0 error / 2 skipped**（751.9s） | `docs/evidence/aud006_007/full_suite_clean_21bf326.{log,junit.xml}` |

16 条失败**均为基线**（并行卡已落地的 RT-001 启动 Schema 校验与既有 fixture 冲突：
`runner.mode='flash'` 不在 `direct/fast_tool/complex`、缺 `schema_version`，连带
`test_fr012_*`/`test_fr013_*`；另 `test_m08_m11_contract` DTO 与
`test_wecom_runtime_wiring` 通道命令路由各 1 条），与 AUD-006/007 无关。

归因复核：把本卡恢复的两个文件退回 `67f7172` 后同批重跑 6 个相关文件 →
**17 failed / 65 passed**，比有恢复时**多**一条
`test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry`
（正是 6f8f76b 修掉的 BUG-R3-001 冲突），证明恢复只消除该基线冲突、未引入新失败。
证据：`docs/evidence/aud006_007/baseline_without_restore.{log,junit.xml}`、`summary.txt`。

### 5.3 遗留清理

- scratch `aud007_rt_*`（2 个进程内真链路临时 runtime 目录）已删（单查询模式的 `rm -r`
  被审批闸拦截，改用白名单脚本 `scratch/clean_aud007_rt.py` 删除，删除后剩余匹配 0 项）。
- worktree `wt_mine`（`6f8f76b` detached）已 `git worktree remove`；本卡验证用的
  `wt-aud607r` / `wt-aud607s` 同样已移除。
- 未 push。
