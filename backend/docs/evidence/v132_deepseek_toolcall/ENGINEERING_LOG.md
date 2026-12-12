# v1.3.2 FIX-DEEPSEEK-TOOLCALL 工程日志

- 卡片：`t_e80e12b2`
- 基线：backend **602775a**（tag `v1.3.2`）
- 分支：`v1.3.2/deepseek-toolcall-fix`（独立 worktree `/opt/data/projects/flash-agent/.worktrees/t_e80e12b2`，未 push、未改 main）
- 诊断：`docs/diag_deepseek_toolcall_20261201.md`
- 提交：
  - `a16842b` fix(deepseek): DSML/文本工具调用兜底解析 + DeepSeek 一等 vendor
  - `eb4d3f5` test(deepseek): 9 证伪 before/after + 真实 DeepSeek 端到端证据
  - 本日志（证据/工程日志提交）

## 1. 根因与修复映射（诊断 §9）

| 诊断项 | 修复 | 代码锚点 |
|---|---|---|
| §9.1 P0 DSML/文本工具调用兜底 | 新增解析器（DSML / `<tool_call>` / `<local_exec>`），`tool_calls` 空且 content 命中文本时在 `flash_runner.py` 原「无 tool_calls → COMPLETED」分支前插入 | `runtime/compat/tool_text_fallback.py`、`runtime/flash_runner.py:_apply_text_tool_fallback` |
| 参数解析失败不执行 | 任一形态畸形/未闭合/参数非 JSON → `error` 非空且 `calls=[]`，保留原文 | 同上 |
| 解析调用走同一审批链路 | 解析成功 → `replace(response, tool_calls=...)` 后继续走既有 `_pending_approvals`（`tool_risk_registry` + `ToolApprovalPolicy`）；privileged `local_exec` 仍挂起审批 | `runtime/flash_runner.py`、`runtime/approvals.py:pending_tool_payload` |
| 未知工具 fail-closed | 只认「spec 或权威注册表声明 + selector 授权」的精确名；否则 `UNRESOLVED_TOOL_INTENT` + `TOOL_NOT_FOUND` 回执，不模糊匹配 | 同上 |
| §9.2 显式未解析状态 | 新增 `StopReason.UNRESOLVED_TOOL_INTENT`；命中工具文本但无法安全解析/未授权/阶段禁止工具 → `INCOMPLETE`，保留原文，不再 `COMPLETED` | `runtime/types.py` |
| §9.3 DeepSeek 一等 vendor | `VENDORS`/`VENDOR_SPECS[deepseek]`（streaming/tool_calls=verified）、`_DETECT_HINTS`（`api.deepseek.com`,`deepseek-`）、`EXTRA_PARAM_WHITELIST`（不含 `chat_template_kwargs`）；关闭思考映射 `reasoning_effort=none`；配置 Schema vendor enum 改为单一来源 `VENDORS` | `shared/protocols/providers.py`、`shared/protocols/config_schema.py` |
| §9.4 可观测性 | provider/flash_runner 记录 `vendor/tools_count/tool_choice/finish_reason/content_bytes/tool_calls/text_tool_intent_detected/adapter.applied-unsupported`（无密钥、无消息内容） | `runtime/provider.py:_record_diagnostics`、`runtime/flash_runner.py:_log_response_diagnostics` |
| §8 风险项 reasoning_content | deepseek vendor 下普通工具轮与审批重放轮回填上一轮 assistant `reasoning_content`（审批回执透传可选键） | `runtime/flash_runner.py`、`runtime/approvals.py` |
| §9.5 P2 配置一致性 | 下发期告警 `TOOL_NOT_DELIVERED` / `TOOL_DISABLED_BUT_MENTIONED`（`runner.mode=direct`、tools 全关、Profile 提到被关工具） | `console/services/config_service.py`、`console/api/routes/config_m2.py` |

## 2. 9 条证伪用例（before 红 → after 绿）

证据：`probe_before_T1_T8.json` / `probe_after_T1_T8.json`（基线 602775a 独立 worktree vs 修复代码）。

| 用例 | before（602775a） | after | 结论 |
|---|---|---|---|
| T1 真实 s1 SSE fixture → Provider | `tool_calls=[local_exec]`，`arguments={"command":"echo hello-diag"}`，`finish_reason=tool_calls` | 同 | 防回归基线绿 |
| T2 解析 §5.2 DSML 原文 | `ModuleNotFoundError: tool_text_fallback` | `1 call`，`local_exec/{"command":"echo hello-diag"}`，确定性 `call_text_*` id | 红→绿 |
| T3 畸形 DSML/坏 JSON/未闭合/无参数 | 函数不存在 | `detected=true,error≠null,calls=[]`（`dsml_parameter_invalid:command` 等） | 红→绿 |
| T4 `direct` + DSML content | `completed/completed`，`final_content`=DSML 原文，`pending=0` | `incomplete/unresolved_tool_intent`，原文保留，零执行 | 红→绿 |
| T5 `fast_tool` + specs=[] + DSML | `completed/completed`，DSML 原文，`pending=0` | `incomplete/approval_required`，`pending=1 local_exec`，零执行 | 红→绿 |
| T6 `fast_tool` + local_exec spec + DSML | `completed/completed`，`pending=0` | `incomplete/approval_required`，`pending=1 local_exec`，零执行 | 红→绿 |
| T7 变异：文本调用跳过审批 | N/A（基线无文本审批路径） | 变异后 T6 **立即红**（`mutation_t6_red.log`），还原后绿 | 审批不可绕过 |
| T8 `detect_vendor`/能力矩阵 | `openai_compatible`、`thinking_disable=unsupported`、`unsupported=[enable_thinking]` | `deepseek`、`thinking_disable=verified`、`unsupported=[]`、patch `reasoning_effort=none` | 红→绿 |
| T9 真实 DeepSeek e2e（55 服） | `no_tools_dsml` / `direct` 均 `completed` + DSML 原文 | 同形状 `approval_required pending=1` / `unresolved_tool_intent`，零执行 | 红→绿 |

补充用例（`tests/test_v132_deepseek_toolcall.py`，17 passed）：未知工具 fail-closed + `TOOL_NOT_FOUND`、坏参数不执行、只读工具走常规执行、`<tool_call>`/`<local_exec>` 形态、两类 reasoning_content 回填、非 deepseek 不回填、配置一致性告警。

## 3. 真实 DeepSeek 端到端（55 服，真实密钥 SecretRef）

环境：55 测试服 `flash-agent-console-1`，只读取 `fa_provider_presets`（preset `deepseek`，`https://api.deepseek.com`，`deepseek-flash`，密钥 `secret_ref_id=a4e76b50-…`，`api_key_len=35`，**无明文**）；代码通过 `PYTHONPATH=/data/fixprobe/src:/app` 叠加（未改 55 服配置、未重启容器）。原始帧与结果见 `real_deepseek/`、`e2e_before.log`、`e2e_after.log`。

| 场景 | before（/app v1.3.2） | after（修复代码） |
|---|---|---|
| tools 下发（结构式 tool_calls） | `incomplete/approval_required`，`pending=1`，零执行 | 同（正常审批链） |
| tools 未下发 + DSML 提示（fast_tool specs=[]） | **`completed`，final_content=DSML 原文，pending=0，零执行** | **`incomplete/approval_required`，`pending=1 local_exec`，零执行** |
| `direct` + DSML 提示 | **`completed`，DSML 原文** | **`incomplete/unresolved_tool_intent`**，原文保留 |
| 批准后重放（after） | — | 真实执行 `echo hello-diag`（`replay_executed`），round-2 `completed`，供应商回执正常 |
| 原始 DSML SSE | `raw_dsml_frame lines=84, dsml_hit=true` | `lines=108, dsml_hit=true`（触发条件仍在，兜底生效） |
| vendor/adapter（after，真实预设） | — | `detect_vendor=deepseek`，adapter `unsupported=[]`，`reasoning_effort=none` |

清理：容器内临时目录已移至 `/data/.trash_fixprobe_t_e80e12b2`（未删除、未动既有栈）；宿主机证据留在 `/var/tmp/fixprobe_t_e80e12b2/`。

## 4. 门禁数字

- 定向回归（runtime/console/审批/UI12/vendor）：`126 passed, 1 skipped`
- 静态门禁：`test_openapi_contract_sync` + `test_sec005_audit_before_after`：`5 passed, 1 skipped`
- 本卡用例：`17 passed`
- **全量 PG 矩阵**：第一次 `2608 passed / 1 failed`（`test_groups_canary.py::test_canary_pilot_then_expand` → `DB_BUSY 503`，共享 PG 并发重试耗尽；单测复跑 **3/3 passed**，与本卡改动无关——未触碰 canary/DB 路径）；**复跑全量 `2609 passed, 8 skipped, 0 failed`（23m08s）**
- 契约：`113 paths`，三副本一致 md5 `ca218ae74894f8341e0cb12b3715c01e`（仓库 / 项目级 / 前端快照，见 `contract_md5.txt`）
- 凭据真实值：0（证据只含 `api_key_len`/`secret_ref_id`；仓库证据目录无 `Bearer`/密钥串）

## 5. 影响面与兼容性

- 结构化 `tool_calls` 路径**未改动**：仍先于兜底判断，行为与原版一致（定向回归 126 passed 覆盖）。
- 文本兜底只对「`tool_calls` 为空且 content 命中 DSML/工具标签」生效；普通答复不触发（`contains_tool_text` 单测）。
- `direct` / `fast_tool` 第二轮等禁止工具阶段：文本工具意图显式 `UNRESOLVED_TOOL_INTENT`（不再静默成功），也不执行。
- `pending_tool_payload` 新增可选 `reasoning_content` 键：仅非空时写入，审批指纹/范围语义不变。
- 契约变化仅 `provider.vendor` / `providers[].vendor` 的 enum 增 `deepseek`（其余 schema 未变）。
