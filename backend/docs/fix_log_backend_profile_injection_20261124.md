# 修复日志：Profile 注入对话链路（人类指令 t_e8b3677c，2026-11-24）

> 人类明确指令：**企微通道必须注入 system_prompt；Profile（SOUL/AGENTS/Skills）必须
> 绑定 runtime 并真实生效于对话**。人类已选定方案「配置下发（可版本化可回滚）」，
> 本草按该方案实现，无自选方案替换。

## 1. 方案落地（对照人类指令 1~5 点）

| 人类指令 | 实现位置 | 说明 |
| --- | --- | --- |
| ① schema 放开 `profile` 键 | `shared/protocols/config_schema.py`（`_PROFILE_SCHEMA`） | 草稿只放引用 `{"profile_id"}`/`{"slug"}`；已发布版本放完整内联 `documents` + `manifest` + `assembled_sha256`/`prompt_chars`。`additionalProperties=false` 仍然拒绝未知键。 |
| ② 发布期内联已发布制品 | `console/services/profile_inline_service.py` + `config_service.publish_version()` | 制品来源 `resource_service` 的**已发布**版本（同 `(kind,path)` 取 `published_at` 最新）。manifest 记 `kind+path+version+sha256`，sha256 与该制品逐字内容一致（不一致 409 `PROFILE_ARTIFACT_SHA_MISMATCH`）。草稿/未发布制品不进线上配置。 |
| ③ runtime 缓存 + 通道注入 | `runtime/config_store.py`（`effective_profile()` / `channel_system_prompt()`）、`runtime/service.py`（`ExecuteRequest.system_prompt`、`_channel_runner`） | 启动时从 `config.json` 恢复 body（含 profile）并缓存拼装结果；`apply_config`/`confirm_healthy`/`mark_unhealthy`/`rollback_to_last_good` 均刷新缓存。`_channel_runner` 每条消息带 `system_prompt`。 |
| ④ 模型自述行由 provider 段生成 | `shared/protocols/profile_prompt.py`（`model_identity_line`/`vendor_label`） | `vendor` 取 `shared/protocols/providers.VENDOR_SPECS[...].label`（Provider 预设标识），`model/base_url` 取 `runtime.config_store.resolve_provider_identity()`（与 `_execute` 实际请求同源：配置 → 环境变量 → 默认）。**换模型只改配置，不改代码**。 |
| ⑤ 超长防护 | 发布期：`profile_inline_service`；运行期：`build_system_prompt(truncate=True)` | 见 §3。 |

拼装顺序（人类指令第 3 点）：`SOUL → AGENTS → 各 skills/*/SKILL.md`（同类按 path 升序），
段间用**分隔行** `\n\n---\n\n` 隔开，每段前一行 `<!-- profile: KIND path vN sha256=... -->`
（可追溯，模型不当作指令），末尾追加模型自述行：

```
你当前使用 {vendor} 的 {model}（endpoint {base_url}）；被问到用什么模型时如实回答这个标识。
```

`USER` / `MEMORY` / `OTHER` 制品**不注入**（不在人类指令要求的 SOUL/AGENTS/Skills 范围内，
避免把用户档案当系统指令）。没有 profile 时仍然注入自述行（「企微通道必须注入
system_prompt」的下限）。

## 2. 回滚语义（实测）

`body.profile` 内联在**版本 body** 里，所以配置回滚（`rollback_runtime` → `desired` 指回旧
版本）时 profile 随 body 一起回滚，不需要第二次查询，也不会出现「配置回滚了、人设没回滚」：

- Console：`effective_config(runtime)` 的 `profile.profile_id`/`documents` 回到旧版本内容
  （`tests/test_profile_injection.py::test_config_rollback_restores_previous_profile`）；
- Runtime：`mark_unhealthy()` 回退 last_good 时 `channel_system_prompt()` 同步回退
  （`test_store_caches_prompt_at_startup_and_on_convergence`）。

profile 在三级继承里按**整段替换**处理（`config_service._highest_layer_profile`）：高优先层
有 profile 就整段覆盖，不会把低层 `profile_id` 与高层 `documents` 深合并成不存在的状态。

## 3. 超长（>65536 字符）处置策略（人类指令第 5 点，已文档化）

`ExecuteRequest.system_prompt` 上限 65536 字符（`PROFILE_PROMPT_MAX_CHARS`）。策略分两层：

1. **发布校验期拒绝（首选，线上唯一会发生的路径）**
   - 发布/校验阶段用该版本自己的 `provider` 段真实拼一次（含自述行、分隔行）；
   - 超限返回 `400 PROFILE_PROMPT_TOO_LONG`，`details = {chars, limit}`，版本不会被发布、
     不会进线上配置；
   - `/config-versions/{id}/validate` 同样给出可读错误（`profile: ... 超过 system_prompt 上限`），
     把问题左移到发布前。
2. **运行期兜底截断（防御纵深）**
   - 只有手工落盘/历史数据绕过 Console 时才会触发；
   - 文档段按预算截断并追加 `…[profile 超出 65536 字符上限，已截断]`，**模型自述行永远保留**
     （截掉它会让「你用什么模型」的回答失真），同时 `WARNING` 日志记录版本号。

另：`ContextBudget.system_prompt_tokens` 默认只有 `total/16`（32K 窗口约 2048 tokens），会把
3000+ 字符的人设静默截断。`runtime/service.py::_budget_with_system_prompt` 现在按实际长度扩
system 预算，除非窗口连「Profile + 最小历史 + 工具 + 输出」都放不下（此时回落默认预算并由
`fit_stats.system_prompt_truncated` 如实标记 + 告警日志）。

## 4. 变更文件

| 文件 | 变更 |
| --- | --- |
| `shared/protocols/config_schema.py` | 新增 `_PROFILE_SCHEMA`（引用/内联两形态）与 `"profile"` 属性、`PROFILE_INLINE_KINDS`、`MAX_PROFILE_DOCUMENTS` |
| `shared/protocols/profile_prompt.py`（新增） | 拼装单一事实源：顺序、分隔行、文档头、自述行、超长（拒绝/截断）、`prompt_chars`/`assembled_sha256` |
| `console/services/profile_inline_service.py`（新增） | 发布期内联：已发布制品解析、manifest、逐字 sha256 核验、各类 4xx |
| `console/services/config_service.py` | `publish_version()` 内联并刷新 `body_sha256`；`validate_version()` 预检 profile；`effective_config_detail()` profile 整段生效 |
| `runtime/config_store.py` | `resolve_provider_identity()`、`effective_profile()`、`channel_system_prompt()` 缓存与刷新点 |
| `runtime/service.py` | `ExecuteRequest.system_prompt`、`_budget_with_system_prompt()`、`_channel_runner` 注入、provider 端点/模型与自述行同源 |
| `tests/test_profile_injection.py`（新增） | 20 个用例（见 §5） |
| `tests/test_bug_r3_001_provider_failure.py` | R3 E2E 期望同步：system 只有一份、对话消息仍只有单份 user 指令 |

## 5. 自测证据

新增 `tests/test_profile_injection.py`（20 passed）：

- `test_schema_allows_profile_reference_and_inline_forms` / `test_validate_config_body_*`：schema 1+
- `test_publish_inlines_published_artifacts_with_manifest_sha256`：manifest path+sha256+version
  逐字核验、`prompt_chars`/`assembled_sha256`/`body_sha256` 自洽
- `test_publish_uses_published_version_not_newer_draft`：草稿不入线上
- `test_profile_with_only_drafts_is_rejected`：只有草稿 → validate 报错 + publish 400
  `PROFILE_NO_PUBLISHED_ARTIFACT`
- `test_manual_inline_documents_are_rejected`（`PROFILE_INLINE_MANUAL`）、
  `test_unknown_profile_reference_reports_not_found`（`PROFILE_NOT_FOUND`）、
  `test_artifact_sha_mismatch_is_refused`（`PROFILE_ARTIFACT_SHA_MISMATCH`）
- `test_prompt_order_and_separator_lines`：SOUL→AGENTS→SKILL 顺序 + 分隔行数量
- `test_model_identity_line_is_generated_from_provider_preset`：strata/llama.cpp/vLLM 三组预设
  自述行随配置变化，SOUL 内容始终保留
- `test_identity_line_without_profile_still_injected`
- `test_publish_rejects_overlong_prompt` + `test_runtime_truncates_overlong_prompt_but_keeps_identity_line`
  + `test_execute_request_rejects_oversized_system_prompt`：超长策略三层
- `test_publish_api_returns_inlined_profile_manifest`：API 发布响应与版本列表如实返回 manifest
- `test_store_caches_prompt_at_startup_and_on_convergence`：进程重启从 `config.json` 恢复、
  收敛刷新、last_good 回退
- `test_config_rollback_restores_previous_profile`：回滚 → 旧 profile
- `test_channel_e2e_injects_profile_into_model_request`：**真实 Runtime app + 真实 HTTP mock-llm**，
  mock-llm 实收 `messages[0].role == "system"`，内容含 SOUL/AGENTS/SKILL、`你当前使用 Strata 的
  mock-small`、真实 endpoint，且配置收敛后新消息用新 SOUL（旧内容不残留）

全量 pytest（含既有回归）与契约导出结果见交付说明（commit message 之外的运行记录）。

## 6. 边界与已知取舍

- 模板层 body 里的 profile 引用同样在**版本发布时**解析（模板本身不下发，只有版本下发）；
- 从已发布版本 clone 出来的草稿即使带着内联 documents，也会按其中的 `profile_id` **重新解析**
  为当前已发布制品，手写内联内容永远不会被直接采信；
- 收敛时 `documents` 上限 128 条（`MAX_PROFILE_DOCUMENTS`），单制品 ≤256KB（沿用制品上限）；
- 本卡不改变 Console「测试运行」（`profile_id` 驱动 L4 测试）的既有语义，也不改前端；
  前端对齐由 t_0977225d 承接。
