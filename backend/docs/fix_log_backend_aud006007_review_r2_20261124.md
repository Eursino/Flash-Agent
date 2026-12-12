# 修复说明：AUD-006/007 审查 R1 的 2 MAJOR + 1 安全 MINOR 闭合（R2）

- 修复卡：`t_870352eb`（[修复] FlashAgent 后端 - AUD-006/007 两 MAJOR 闭合）
- 审查报告：`docs/code_review_report_aud006_007_r1.md`（62 观测点，`approved=false`）
- 修复基线：`9b8339e`（main tip；审查基线 `09b7260` 为其祖先，`git merge-base --is-ancestor` 通过）
- 修复分支：`t_870352eb`（隔离 worktree，未 push）
- 日期：2026-11-24

---

## 0. 结论摘要

| 问题 | 级别 | 状态 | 效果断言 |
|---|---|---|---|
| M-1 `discover` 失败审计写后回滚 | MAJOR | **已闭合** | `test_discover_failure_audit_is_committed` 等 3 条 |
| M-2 `McpHttpClient` endpoint 语义变更未同步契约/回归 | MAJOR | **已闭合** | 语义矩阵 + 5 处调用点效果断言 + 文档契约断言，共 12 条 |
| m-2 URL userinfo 进 502 / 审计 / 日志（`security_issues=1`） | MINOR（安全） | **已闭合** | `test_discover_failure_never_leaks_credentials` + 脱敏单点 1 条 |
| m-5 归一健壮性（scheme 不校验 / query 拼错） | MINOR | 顺带闭合 | 语义矩阵 + scheme 拒绝 4 条 |

新增用例：`tests/test_aud006007_review_r2.py`（26 用例，全部亲跑通过）。
全量 pytest（终态树）：**977 passed / 2 failed / 2 skipped**（584.24s）—— 2 条失败为
OpenAPI 契约基线漂移（干净基线同样失败）与登录计时用例的负载抖动（单独复跑通过），
均与本次改动无关，归因见 §4。

---

## 1. M-1：失败审计不落库 → 独立提交

### 缺陷机制
`console/api/deps.py::get_db` 在请求以异常结束时执行 `db.rollback()`。`discover` 的
失败分支先 `_audit(..., outcome="failure")` 再 `raise ApiError(502, ...)`，审计行走的是
同一个请求事务 → 随 502 一起回滚，`GET /audit-events` 完全看不到失败（审查
PROBE-603-f / PROBE-606：`auth.login/failure` 在库，discover 失败行不在）。后果是
「反复探测不可达或 SSRF 目标零审计痕迹」，仅剩可轮转的 WARNING 日志。

### 修复
1. `console/services/audit_service.py::record_failure_audit_committed`：写 failure 审计 +
   **立即 `db.commit()`**；审计写失败只 `logger.warning` 并 `rollback`（合规审计是旁路，
   不能把原本的 502 变成 500）；返回是否落库。形参显式 `before=`/`after=`，符合
   `tests/test_sec005_audit_before_after.py` 的静态扫描口径（不吞 `**kwargs`）。
2. `console/api/routes/resources.py::_audit_failure_committed`：带 principal/request
   上下文的一层包装，失败分支统一走它。
3. 同批收敛「同类缺口」（报告建议同批修）：`discover` 失败、provider-preset 发现失败、
   channel approve 失败 ×2、`runner_policy.publish` 校验被拒。`test_cases.py` 的导出
   失败审计本就跑在独立会话（`_record_export_audit`），未改。
4. discover 失败审计补 `detail={discovered, transport, exception, reason}` —— 之前
   `detail_json` 是 `{}`，管理员在审计面看不到「为什么失败」。`after.error` 只落哈希，
   `detail` 是可判定摘要（已脱敏，见 §3）。

### 效果断言（`tests/test_aud006007_review_r2.py`）
- `test_discover_failure_audit_is_committed`：真 mock-mcp 的错路径 → 502 →
  ① 直查 `fa_audit_events`：`action=mcp.server.discover` / `outcome=failure` /
  `target_id=<server>` 行**存在**，actor/ip/request_id/前后态哈希齐全，`detail.reason`
  含 `404` 与 endpoint 语义提示；② `GET /api/v1/audit-events?...&outcome=failure`
  能读到该行；③ 失败不污染 `tool_cache_version`（既有口径不回归）。
- `test_discover_failure_audit_survives_multiple_attempts`：连续 3 次失败 → 3 条审计。
- `test_success_discover_still_audits_once`：成功路径仍是 1 条 `success` 审计（独立提交
  没有造成重复写）。
- **对照跑（断言非空证明）**：把该分支临时还原成旧实现（`_audit` + 不 commit），
  上面 2 条用例立即失败（`assert rows` → `[]`），日志
  `docs/evidence/aud006007_review_r2/control_m1_old_audit_no_commit.log`。

---

## 2. M-2：endpoint 语义变更 → 契约同步 + 5 处调用点回归

### 语义（唯一实现：`runtime/mcp_client.py::mcp_endpoint_url`）
| 配置 | 实际 POST |
|---|---|
| `http://mock-mcp:8091/mcp` / `…/mcp/` | `http://mock-mcp:8091/mcp`（**不再**二次拼接） |
| `https://mcp.example.com/v1/mcp` | 原样 |
| `http://host/api`（前缀语义） | `http://host/api`（**不追加** `/mcp`） |
| `http://mock-mcp:8091` / `…/` | 补默认 `/mcp` |
| `http://h:1?token=abc` | `http://h:1/mcp?token=abc`（先剥 query 再补路径，m-5） |
| `ftp://` `file://` `ws://` | 拒绝 `McpError`（m-5：文案说 http(s) 就必须真拒绝） |

### 契约/文档同步
- `docs/deployment/05_runtime.md`：`FA_MOCK_MCP_URL`/`FA_MCP_URL` 行改为「**完整
  JSON-RPC 端点**」，新增 **§2.4 MCP 端点语义** —— 归一矩阵、**升级注意**（旧前缀式配置
  升级后 404 → 工具面为空的机制与排查方法）、脱敏说明。
- `docs/deployment/07_config_secrets.md` §3.2：`endpoint` 是完整端点、前缀会被原样请求，
  并指向 `05_runtime.md §2.4`。
- 项目级副本 `/opt/data/projects/flash-agent/docs/deployment/{05_runtime,07_config_secrets}.md`
  与前端仓副本 `frontend/flash-agent-frontend/docs/deployment/05_runtime.md` 同步更新
  （三份原本逐字节一致，避免再次漂移）。

### 可诊断性（避免「静默 404」）
`McpHttpClient._rpc` 的 4xx 报文除脱敏 URL 外，404 追加提示
「endpoint 必须是完整 JSON-RPC 端点（如 http://host:8091/mcp），有路径即按该路径请求
（不再自动追加 /mcp）」。**不做**自动回退重试：向运维没有配置的路径再发一次请求，
比报错更难排查，也与「endpoint 即端点」的单一口径冲突。

### 5 处调用点逐点效果断言
| # | 调用点 | 断言 |
|---|---|---|
| ① | `console/api/routes/resources.py::_default_mcp_fetcher` | `/mcp` 与 host-only 两种配置都对真 mock 拿到 4 工具 |
| ② | `runtime/tool_runtime.py::build_mcp_executor` | `client.rpc_url` 分别为配置值 / `host+/mcp`，工具集一致 |
| ③ | `runtime/channel_tools.py::build_channel_tool_payloads` | `FA_MOCK_MCP_URL` = `/mcp` → 下发的 payload 含 `search_docs`；前缀配置 → `[]` 降级 + 告警含 404/提示且**不含**查询串 |
| ④ | `runtime/case_runner.py::_build_handlers` | MCP handler 的 client `rpc_url` == 配置值，且真实 `tools/call` 可执行 |
| ⑤ | `runtime/test_executor.py::_mcp_check`（测试中心 L3） | `/mcp` 与 host-only 均 `status=succeeded`、`tools` 非空 |
| — | 语义矩阵 / scheme 拒绝 | `test_endpoint_contract_matrix`（9 例）、`test_endpoint_contract_rejects_non_http_scheme`（4 例）、`test_prefix_endpoint_fails_loudly_not_silently`、`test_deployment_docs_state_endpoint_contract` |

---

## 3. m-2（`security_issues=1`）：URL 内嵌凭据的出口脱敏

### 缺陷
`resources.py::_discovery_reason` 只替换 `?query`，**不抹 userinfo**：异常文本回显的是
`rpc_url`，`http://svc:pass@host/mcp` 的口令会同时进 502 `message`/`details.reason` 与
审计 `detail`（审查 PROBE-602g/h/i）；`runtime/tool_runtime.py`、`runtime/channel_tools.py`
的发现失败告警也直接打印完整 `FA_MCP_URL`。

### 修复
- 新增 `shared/protocols/urls.py`（console 与 runtime 都能 import 的唯一共享层）：
  `redact_url`（保留 scheme/host/port/path，抹 userinfo，query 折成 `?…`）、
  `redact_urls`（整段异常文本）、`url_has_userinfo`（出站前纵深检查）。
- 出口收口：`_discovery_reason`、`McpHttpClient` 的 4xx 报文、`tool_runtime` 与
  `channel_tools` 的告警日志全部走同一函数。

### 效果断言
`test_url_redaction_primitives`（userinfo/query/非 URL/IPv6 友好）、
`test_discover_failure_never_leaks_credentials`（注入含 `user:pass@` 与 `access_token`
的异常的 fetcher → 502 全量 JSON 与审计 `detail_json` 都不含口令/token，且查询串呈 `?…`）。
对照跑：还原旧 `_discovery_reason`（只抹 query）→ 用例立即失败并打印泄露报文
（`control_m2_old_reason_leaks_userinfo.log`）。

---

## 4. 全量回归

终态树（`b7e47e8`，含全部改动）上的全量跑：

```
cd <worktree> && PYTHONPATH=$PWD .venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
  --junitxml=docs/evidence/aud006007_review_r2/full_suite.junit.xml
→ 977 passed, 2 failed, 2 skipped in 584.24s
```

两条失败均为**与本卡无关**的既有/环境问题：

1. `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec`
   —— `/api/v1/runtimes/self/provider-secrets:resolve` 在 app spec 有、在
   `docs/contracts/openapi.json` 没有。**基线即失败**：同一命令在干净 `9b8339e`
   worktree（无本次任何改动）上同样失败（`baseline_openapi_drift_9b8339e.log`）。
   根因是 DEF-PV001-01 卡新增路由后未重导契约；该文件同时是并行卡在改的热点
   （审查 INFO-3），按「谁改路由谁重导」原则留给契约卡，本卡不动 `openapi.json`。
2. `tests/test_auth_rbac.py::test_login_timing_unknown_vs_existing_user_within_ratio`
   —— 登录计时侧信道用例在**负载**下抖动（`ratio=2.07`，阈值 2.0；
   existing=0.0825s / missing=0.1705s）。同一棵树首次全量跑（536s，机器较空）该用例
   通过；单独复跑亦通过（`auth_timing_flake_rerun.log`）。本卡未触碰 `console/api/routes/auth.py`。

首次全量跑（`b7e47e8` 前一个仅差一处日志换行的树）：**978 passed / 1 failed / 2 skipped**，
唯一失败同上是 OpenAPI 基线漂移。

`tests/test_aud006007_review_r2.py` 26 passed；目标用例复跑
`test_aud006_mcp_discovery.py`（17）+ `test_aud007_approval_session_journal.py`（10）+
`test_sec005_audit_before_after.py` 全绿（`focused_suites.log`）。

> 基线漂移说明：本卡分支基于审查确认的 `9b8339e`；此后 main 又前进了 CM-003/SEC-007
> 证据提交（`fleet.py` / `models.py` / 迁移 0008-0009），与本卡改动文件**零重叠**，
> 故未 rebase（保持「基于审查基线修」的可比对性）。

---

## 5. 未处理（按报告口径留给后续卡/既定设计）

- `m-1` 失败回执缺 API 级用例（AUD-007 侧，审查已用 PROBE-702 证明实现可用）。
- `m-3` 失败 receipt 缺 `decided_by`/失败码（回执字段扩展，涉及 Runtime 协议）。
- `m-4` 归档日志「12 passed」与 `config_store` 恢复来源补正（纯文档，属 AUD-006/007
  归档日志，不在本卡代码面）。
- `m-6` `sse` 文案与 `connect_timeout_ms`/`call_timeout_ms` 区分（需产品口径决定是否
  实现 SSE 发现）。
- `INFO-1/2/3/4`：既有设计/CI 建议/并行热点提示，非本卡范围。
