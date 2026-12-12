# TEST-004 预置用例库 + TEST-005 脱敏测试报告导出（交付说明）

**卡片**：t_664aea27（审计矩阵 G-20 / G-21，P1）
**范围**：`backend/flash-agent-backend`（Console + Runtime + shared 协议）
**日期**：2026-11-24

---

## 1. 交付内容

| 需求 | 交付 | 位置 |
|---|---|---|
| TEST-004 预置用例库 | 7 个用例（无工具问答/单 MCP/并行只读 MCP/工具超时/错误 JSON/短上下文/断连恢复）**单一事实源** | `shared/protocols/test_cases.py` |
| TEST-004 用例库 API | `GET /api/v1/test-cases`、`GET /api/v1/test-cases/{case_id}`（预填参数 + 断言清单） | `console/api/routes/test_cases.py` |
| TEST-004 按用例发起 | `POST /api/v1/runtimes/{runtime_id}/tests/cases/{case_id}`（参数预填，需 `Idempotency-Key`） | 同上 |
| TEST-004 用例执行 | Runtime 侧确定性夹具执行器：真实 SSE 解析 + 真实工具执行器 + 真实 trace 断言 | `runtime/case_runner.py`、`runtime/test_executor.py` |
| TEST-005 报告导出 | `GET /api/v1/runtimes/{id}/tests/export`、`GET /api/v1/tests/{id}/export`（JSON / Markdown） | `console/api/routes/test_cases.py`、`console/services/test_report_service.py` |
| 用例快照/结果落库 | `request_json.case` + `result_json.case`（无新表、无迁移） | `console/services/test_case_service.py`、`console/control/handlers.py` |

## 2. TEST-004：为什么这样执行

预置用例不是「换个提示词再点一次测试」——它们要能真实复现**工具轮次、工具超时、错误
JSON、断连恢复、短上下文裁剪**。`runtime/case_runner.py` 的做法：

1. 模型响应由本地 `httpx.MockTransport` 生成 **SSE 帧**，走的是**真实**
   `OpenAICompatibleProvider` 解析路径（流式分帧、tool_calls 增量、usage），
   而不是伪造一个 `ModelCallResponse` 塞给 Runner；
2. 工具执行走**真实** `build_tool_executor`（含效果账本外层）：配了 MCP 端点走真实
   MCP 调用，否则用本地只读夹具，并在结果里如实标注 `tool_source=local_fixture|mcp`；
3. 断言读**真实 trace**（`model_calls` / `tool_rounds` / `recovery_calls` / `tools_used`）
   与**真实墙钟耗时**；
4. 用例断言**决定** `passed`：例如「工具超时」用例期望 `state=timeout`，真的被掐断
   才算通过；`bad_json` 期望结构化 `provider_error`（不谎报成功）。

用例 `case_passed` 与底层 `run_state` **同时**保留（`result_json.case`），报告里两者都
展示——不会把「超时被正确处理」写成「跑成功了」。

## 3. TEST-005：报告内容与脱敏

报告字段：环境版本（Console version + `FA_BUILD_REVISION` build/commit、Runtime 版本/
协议/生效配置版本与 sha256）、参数（等级/模式/用例/工具策略/超时/工具名清单）、耗时
（`metrics.total_ms`，缺失时按时间戳推算）、结构化错误、基线对照（同 Runtime 同
等级+同用例历史成功 Job 的中位数；样本 <2 时如实 `insufficient_samples`；混合范围按
(等级,用例) 分组）。

脱敏是**强制**的三层：

1. **键级**：敏感键（api_key/secret/token/password/nonce/encrypted…）与用户内容键
   （prompt/transcript/messages/content/arguments/answer…）整值 `[REDACTED]`；计数类
   键（`prompt_tokens`/`max_tokens`）不属于凭据，显式豁免；
2. **值级**：字符串内的 Bearer / `sk-` / JWT / `key=value` / 私钥块 / URL 凭据 /
   企业微信 corpsecret / 手机号 / 邮箱一律替换；
3. **导出前断言**：序列化结果再扫一遍（密钥样式 + 原始 prompt 回显），命中任何一条
   即 **500 `REPORT_REDACTION_FAILED`** 拒绝导出，并落 `test.report.export` 失败审计。

导出响应带 `X-Redaction-Policy` / `X-Redaction-Scan: passed` 头，成功导出落审计
（格式、条数、基线来源、扫描结论）。

## 4. 证据（效果级）

```
.venv/bin/python -m pytest -o addopts="" --junitxml=...   # 全量
836 passed, 1 skipped  (339s)
tests/test_test_cases_reports.py .........................  35 passed
```

关键断言（均为真实行为，非状态字段）：

- 7 个用例全部真实执行通过，断言 `actual` 非空；
- 并行只读：`tool_rounds == 1` 且两个工具都有真实结果（同一轮内执行）；
- 工具超时：3000ms 慢工具 + 2s 超时 → `state=timeout`、墙钟 ≤2.5s、`tools_used == []`；
- 错误 JSON：`stop_reason=provider_error`、错误含 `JSON`、无可见答案；
- 短上下文：4K 窗口 → `dropped_messages>0`、系统提示被截断、最新消息保留；
- 断连恢复：首次连接失败 + 1 次恢复请求，`recovery_calls>=1` 且最终有可见答案；
- 用例断言有效性反证：deny `search_docs` 后单 MCP 用例 `passed=False` 且给出断言失败原因；
- 导出：JSON/Markdown 含环境版本（含 commit）、参数、耗时、错误、基线；凭据与原始
  prompt 0 命中；自检命中时拒绝导出并留失败审计（测试通过 monkeypatch 构造泄漏序列化）。
- 端到端：Runtime 真跑 `parallel_read_mcp` → Console 落库 → `GET /tests/{id}` 返回断言
  明细 → Markdown 导出含「预置用例断言」段。

## 5. 已知边界（如实）

- 用例执行使用**确定性夹具**（本地 SSE 脚本 + 本地只读工具），`tool_source` 在结果里
  标明。工具来源由**用例定义**的 `tool_backend` 决定（`fixture` 默认 / `mcp` 显式声明），
  **不再由部署环境决定**：即使 Runtime 配了 `FA_MOCK_MCP_URL`，夹具用例仍走本地夹具
  （`tests/test_test_cases_reports.py::test_fixture_cases_ignore_configured_mcp_endpoint`）；
  只有显式声明 `tool_backend=mcp` 的用例才连真实 MCP，且未配置端点时结构化失败而不是
  静默降级。生产真实链路仍由 L1~L4 + E2E 覆盖。
- 用例工具受**同一授权口径**约束（`tools.allowed` / `denied`）：显式白名单外的用例工具
  既不下发也不执行，被挡下的工具与原因落在 `result_json.case.blocked_tools`；空白名单
  （控制台默认「未配置任何工具」）下夹具用例按 Runtime 内建只读夹具处理，真实 MCP 用例
  仍然全禁。真实 MCP 通道同时下发 `X-MCP-Allowed-Tools`（仅本用例获准的工具名）。
- 导出为**同步**生成（单次最多 200 条 Job），超限需缩小范围/时间窗口。按用例过滤时
  `case_id` 只存在 `request_json` 里，导出逐页扫描直到凑满 `limit` 或游标耗尽，扫描量
  通过 `X-Export-Scanned` 如实回报（不会再有「有数据却 404」）。
- 报告不含 prompt/答案正文（按需求只保留脱敏摘要），排障需要正文时走单次 Job 详情
  （`save_transcript` 显式开启）。

> 复审 r1（BLOCKER-1 / MAJOR-2/3/4 / 安全 MINOR-5/6/7）的修复与证据见
> [`fix_log_backend_test004_005_r1_fixes_20261124.md`](./fix_log_backend_test004_005_r1_fixes_20261124.md)。

## 6. 变更文件

```
shared/protocols/test_cases.py            (新增) 用例事实源
runtime/case_runner.py                    (新增) 确定性用例执行 + 断言
runtime/test_executor.py                  (修改) 用例分发 + 结果回填
console/api/routes/test_cases.py          (新增) 用例库/发起/导出路由
console/services/test_case_service.py     (新增) 预填参数 + 快照落库
console/services/test_report_service.py   (新增) 报告构造 + 脱敏 + 扫描断言
console/control/handlers.py               (修改) 用例结果写 result_json.case
console/main.py                           (修改) 注册路由
docs/contracts/openapi.json               (重新导出) +5 paths
tests/test_test_cases_reports.py          (新增) 35 条效果级用例
```
