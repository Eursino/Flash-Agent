# v1.3.2 FIX-DEEPSEEK-TOOLCALL-R2：ReDoS + 6 MINOR 修净证据包

- 卡片：`t_82fad75c` / `[v1.3.2][FIX-DEEPSEEK-TOOLCALL-R2]`
- 审查依据：`docs/code_review_report_v132_deepseek_toolcall_r1.md`（approved=false：1 MAJOR + 6 MINOR）
- 分支：`v1.3.2/deepseek-toolcall-fix`，基线 **3e395a1** → 本卡提交（未 push、main 未动）
- 代码：`runtime/compat/tool_text_fallback.py`（重写为线性解析）、`runtime/flash_runner.py`、
  `runtime/approvals.py`、`runtime/provider.py`、`shared/protocols/providers.py`、
  `console/services/config_service.py`、`docs/deployment/07_config_secrets.md`
- 用例：`tests/test_v132_deepseek_toolcall_r2.py`（21 条）

---

## 1. MAJOR-1：ReDoS / 事件循环阻塞（阻断项）

### 1.1 修法

旧实现四个正则都用 `(.*?)` + `re.DOTALL` 在**全文**上 `finditer`：N 个未闭合开标签时，
每个起始位置都向后扫到结尾 → O(N²)。解析器是**同步**调用，一次病态响应就把整个 Runtime
事件循环卡住，且 `asyncio.timeout` 无法打断（run 自带 timeout 失效）。

修复（`runtime/compat/tool_text_fallback.py`）：

1. **线性配对**：开/闭标签各自用**有界**正则一次扫出（属性窗口 `_MAX_ATTR_CHARS=300`），
   再用单调指针 `_pair_matches()` 复现「非贪婪、左到右、不重叠」的 `finditer` 语义（O(N)，
   零回溯）。DSML `calls/invoke/parameter`、`<tool_call>`、`<local_exec>` 与
   `local_exec` 子标签（原 `(.*?)</\1>` 反向引用）全部改为该机制。
2. **规模上限**：`MAX_PARSE_BYTES = 256KB`，超限且确实含调用结构 →
   `content_too_large_for_parse`，`calls=[]` → 上层 fail-closed（未解析工具意图），不执行。
3. **回归用例**：`tests/test_v132_deepseek_toolcall_r2.py::test_major1_*`（4 形态 × 88KB/220KB
   绝对阈值 + 线性比、超长 fail-closed、三形态不回归、residual 保留）。

### 1.2 证伪（同一探针 `probe_redos_r2.py`，before=3e395a1 / after=本卡）

| 形态 | 规模 | before | after |
|---|---|---|---|
| `<tool_call>`×N 无闭合 | 22KB | 66.2ms | **1.7ms** |
| | 88KB | **1051.2ms** | **7.2ms** |
| | 220KB | **>5000ms（超时）** | **17.0ms** |
| `<｜DSML｜calls>`×N | 22KB | 73.8ms | **2.7ms** |
| | 88KB | **1174.4ms** | **10.7ms** |
| | 220KB | **>5000ms** | **26.8ms** |
| `<local_exec>`×N | 88KB | **1028.1ms** | **1.9ms** |
| | 220KB | **>5000ms** | **4.7ms** |
| `<｜DSML｜invoke>`×N | 220KB | 5.3ms（旧实现提前报 missing block） | **25.5ms**（同量级，线性） |
| 4 形态混合 220KB | — | **>5000ms** | **28.5ms** |
| 事件循环（in-loop 解析） | 220KB | 3.7s 量级、ticker 0 次（审查报告 §3） | 28.2ms、ticker 4 次 |
| 263KB（> MAX_PARSE_BYTES）含真实调用 | — | 不拒绝（继续 O(N²) 风险） | **17.8ms**，`error=content_too_large_for_parse` |

> 原始日志：`redos_before.log` / `redos_after.log`（探针 `probe_redos_r2.py`，命令见文件头）。

---

## 2. 六个 MINOR 逐项证伪

### MINOR-1（裸字样误判）——**已修**

`contains_tool_text()` / 解析入口改为要求**完整调用结构**：DSML 必须是
`<|DSML|` + `calls>`/`invoke name=`/`parameter name=`；`<tool_call>` 后必须跟 JSON 或闭标签；
`<local_exec>` 后必须跟子标签或闭标签。

| 输入 | before | after |
|---|---|---|
| `"DSML 是一种把工具调用写在文本里的标记语言…"` | 判未解析意图（incomplete） | **detected=False，正常答复** |
| `"查看文件 cat <local_exec.log> 的内容"` | `local_exec_unclosed` → 未完成 | **detected=False** |
| `"系统支持 <tool_call> 这种标签形式…"` | 判未解析意图 | **detected=False** |
| 未闭合 `<tool_call>{"name":…}` | `tool_call_unclosed` | **仍然检测** → 未解析（fail-closed 未削弱） |
| 未闭合 `<local_exec><command>ls` | `local_exec_unclosed` | **仍然检测** → 未解析 |

用例：`test_minor1_bare_markup_mentions_are_not_tool_intent`、
`test_minor1_real_structure_is_still_detected_and_fail_closed`。
原始探针：`redos_after.log` 的 `prose detected=False` 三行。

### MINOR-2（示例被当真实调用）——**已修（示例不审批/不执行 + 回执标来源）**

只把**明确标注**为示例的片段当示例：行内反引号引用、含
`示例/例子/举例/例如/比如/不是真的…/example/e.g./sample` 标记的行（以及该行以 `：` 引出的
1~2 行）、由示例标记引出的围栏代码块。其余标记**仍按真实调用处理**（保守 fail-closed）。

- 单测：`test_minor2_documented_example_is_not_parsed_as_call`（4 形态）、
  `test_minor2_example_does_not_create_approval_or_execute`（COMPLETED、pending=0、executed=0）、
  `test_minor2_unmarked_text_call_requires_approval_with_source`。
- 审批单标注：`pending_tool_payload(..., source="text_fallback")`（只对 `call_text_*` 调用），
  不参与指纹/审批语义（`canonical_call` 仍只看 name/id/arguments）。
- **真实 DeepSeek（55 服）**：让模型「只给格式示例、不要执行」→ 模型答
  「下面只是格式示例，不会实际执行命令：```…DSML…```」→ `completed`、`pending=0`、
  `executed=[]`、日志 `text tool markup is a documentation example … not parsed, no approval,
  no execution`（`r2_e2e_evidence.json` 的 `example_not_executed`）。

### MINOR-3（结构化 + 文本混合态静默丢弃）——**已修**

旧实现 `if response.tool_calls: return` 直接放行，文本意图被丢弃且 run 仍 COMPLETED。
现在走 `_apply_mixed_text_intent()`：

- 文本意图安全可解析 → **合并**进同一批调用，一起过审批/执行，并记 WARN
  `mixed tool intent: structured=[…] text=[…] -> merged into one batch (no silent drop)` +
  诊断字段 `text_tool_intent_merged=true`；
- 文本意图坏参数 / 工具未知 → 整轮 `UNRESOLVED_TOOL_INTENT`
  （`mixed_parse_failed:*` / `mixed_unknown_tool:*`），fail-closed。

用例：`test_minor3_mixed_structured_and_text_calls_are_merged`（search_docs + 文本
`local_exec` → `approval_required`，pending 只有 privileged 那条且 `source=text_fallback`，
`tool_results=[]`）、`test_minor3_merge_really_executes_both_when_no_approval_needed`
（两条只读 → 都真执行，证明「真合并」）、`test_minor3_mixed_with_unknown_text_tool_fails_closed`、
`test_minor3_mixed_with_broken_text_fails_closed`。

### MINOR-4（DeepSeek 关思考被静默覆盖 + 回执自相矛盾）——**已修**

`adapt_thinking()` 新增 `report["conflicts"]`：DeepSeek 上 `enable_thinking=false` 与
`reasoning_effort=high` 压在同一字段时，按 `enable_thinking=false` 生效，被忽略的取值如实报出，
`applied` 不再自相矛盾；诊断加 `adapter.conflicts`（`runtime/provider.py`）。

| 断言 | before | after |
|---|---|---|
| `patch` | `{"reasoning_effort": "high"}`（思考仍开） | **`{"reasoning_effort": "none"}`** |
| `applied` | 同时含 `reasoning_effort=none(关闭思考)` 与 `reasoning_effort=high` | 只含前者 |
| `conflicts` | 无此字段 | `[{parameter: reasoning_effort, requested: high, winner: enable_thinking=false, …}]` |

用例：`test_minor4_deepseek_thinking_conflict_is_reported_not_faked`、
`test_minor4_no_conflict_when_effort_agrees`、`test_minor4_other_vendor_keeps_two_fields`；
真实环境（55 服容器内、真实 vendor detect）复跑见 `r2_e2e_evidence.json` 的 `thinking_conflict`。

### MINOR-5（部署文档 vendor 枚举）——**已修**

`docs/deployment/07_config_secrets.md:51` 与 `:118` 的枚举补 `deepseek`（并注明 detect 规则），
另加一段「思考开关冲突」语义说明。用例 `test_minor5_deployment_doc_vendor_enum_lists_every_vendor`
以 `VENDORS` 为单一来源逐项比对文档。

### MINOR-6（告警只扫 body.profile + 否定句误报）——**已修**

`tool_delivery_warnings()` 改为 `_instruction_texts()`：显式收集 `profile.documents[].body`
（含 `kind=SKILL`）、`profile.skill_files[].body`，并兼容 `profile.skills/instructions/system_prompt`
与**草稿形态** `body.skills/instructions/system_prompt`；`_mentioned_tools()` 对**同一分句**
（`。；;！!？?`、换行为界）内的否定词（不要/禁止/never/do not/avoid…）跳过。

| 场景 | before | after |
|---|---|---|
| 技能正文「用 local_exec 运行报表脚本」+ `tools.local_exec=false` | 无 `TOOL_DISABLED_BUT_MENTIONED` | **有**（`field=profile/skills`） |
| `skill_files[].body` / 草稿 `body.skills[]` 提到工具 | 无告警（漏扫） | **有** |
| 「不要使用 local_exec」「Never use local_exec」 | 误报 | **不报** |
| 「不要使用搜索引擎；需要取数时用 http_request」 | 否定窗口把后半句也吞掉 | **只报 http_request** |

用例：`test_minor6_*`（4 条）。

---

## 3. 安全核心复跑 + 变异（审批不可绕过 / fail-closed / 不静默 COMPLETED）

`probe_sec_core_r2.py` 8 个场景（after）：

| 场景 | 状态 | 执行 | 待审批 |
|---|---|---|---|
| S1 `direct` + 真实 DSML | `unresolved_tool_intent` | 0 | 0 |
| S2 `fast_tool` + 工具未下发 + DSML | `approval_required` | 0 | 1（privileged, `source=text_fallback`） |
| S3 `fast_tool` + 有 spec + DSML | `approval_required` | 0 | 1（同上） |
| S4 未知工具文本调用 | `unresolved_tool_intent` + `TOOL_NOT_FOUND` | 0 | 0 |
| S5 DSML 参数坏 | `unresolved_tool_intent`（`parse_failed:dsml_parameter_invalid`） | 0 | 0 |
| S6 未闭合 `<tool_call>` | `unresolved_tool_intent`（`tool_call_unclosed`） | 0 | 0 |
| S7 文档示例 | `completed` | 0 | 0 |
| S8 混合态（结构化只读 + 文本 privileged） | `approval_required`（合并） | 0 | 1 |

变异（在本卡代码上临时改、跑完 `git checkout` 复原，复原后 `git status` 干净）：

| 变异 | 改法 | 结果 |
|---|---|---|
| **m1 文本调用免审批** | `_pending_approvals()` 跳过 `call_text_*` | S2/S3 直接**执行** `local_exec:echo r2`、S8 变 `completed` 且执行两条 → 审批闸门确实压在文本路径上（`mut1.jsonl`） |
| **m2 屏蔽未解析态** | `if blocked is not None and False` | S1/S4/S5/S6 全部变 **`completed`** → `UNRESOLVED_TOOL_INTENT` 分支仍是阻止静默成功的唯一代码（`mut2.jsonl`） |

---

## 4. 门禁数字

- **定向回归**（approval / runner / vendor / config 相关 15 文件，无 PG env 会话）：
  `229 passed`，41 个 `errors` 全是「`FA_TEST_DB_DIALECT=postgres 需要 FA_TEST_PG_URL`」
  的 PG 专属夹具（由 §4.1 全量矩阵覆盖）；本卡 21 条新用例全绿。
- **全量 PG 矩阵**：见 §4.1（PG 16.16，`secret/pg.env`）。
- **契约**：本卡未改 schema/路由 → 重导后 `113 paths`，md5 **`ca218ae74894f8341e0cb12b3715c01e`**
  五份一致（仓库副本、项目级 `/opt/data/projects/flash-agent/docs/contracts/openapi.json`、
  前端快照 `frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json`、
  本次重导的 `--output` / `--repo-output` 两份），无需契约变更提交。
- **凭据**：`secret/*.env` 取 5 个敏感真实值当针，扫本分支相对 `602775a` 的 40 个改动文件
  → 真实值命中 **0**，凭据形态正则命中 **0**（`credscan.log`）。
- **真实 DeepSeek（55 服）**：`r2_e2e_evidence.json` —— tools 下发 → `approval_required`(pending=1、
  executed=0)；tools 未下发 + DSML → `approval_required`(executed=0)；`direct` + DSML →
  `unresolved_tool_intent`(原文保留)；示例 → `completed`(零执行)；思考冲突 → conflicts 如实上报。
  55 服未改配置/未重启容器，容器内临时目录已移入 `/data/.trash_r2/`。

### 4.1 全量 PG 矩阵

- 环境：PG 16.16（`secret/pg.env`），`FA_TEST_DB_DIALECT=postgres` + `FA_TEST_PG_URL`，
  `pytest -o addopts="" -q -p no:cacheprovider tests --junitxml=pg_full_r2.xml`
- 结果：**`2630 passed, 8 skipped, 0 failed`（1381.90s / 23:01）**
  - 基线同口径（3e395a1）为 `2609 passed, 8 skipped` → 本卡新增 21 条用例全部计入且全绿，
    0 回落（本树 `0 failed`，无 flake 复跑需求）。
  - 跳过 8 条为既有平台/环境类跳过（与基线同一批）。
- 原始产物：`pg_full_r2.log`（第 1~24% 进度 + 汇总行）、`pg_full_r2.xml`（逐用例）。
