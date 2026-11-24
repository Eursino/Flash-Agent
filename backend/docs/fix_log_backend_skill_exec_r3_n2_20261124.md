# 修复日志：MAJOR-N2 —— `privileged` 判定脱离上下文预算（权威风险注册表）

> 触发：技能执行 R3 审查 `approved=false`（`docs/code_review_report_skill_exec_r3.md`
> §MAJOR-N2，security；**既有缺陷**，`8ee55bb` 同样复现）。
> 分支：`t_a7e0a397`（在 R2 MAJOR-N1 修复 `9cd9a9e` 上继续）。本卡 `t_65d5f0c2`。
> 范围：**只修 MAJOR-N2**；R3 的 MINOR-N1/N2/N3 与结转项未动（见 §6）。

---

## 0. 结论先行

| 项 | 修复前（审查 C6/T7 实测） | 修复后（本卡证据） |
|---|---|---|
| 极端预算下 `local_exec` 的 Schema | 被 4096 token 预算裁掉（`sent_tools=[]`） | **固定保留**（pinned），模型仍能看见并使用（功能面） |
| 极端预算下未批准的 `local_exec` | `write_authorized=True` → `business_write` → **免审批真实执行**（`after.txt` 写出、`approval_required=false`） | 权威注册表判定 `privileged` → **重新挂起审批**、零副作用（`APPROVAL_REQUIRED`，`pending=1`） |
| spec 完全缺失（未知工具/被裁） | 退化为 `business_write` → 写授权上下文直通 | **fail-closed 到 `privileged`**（未知工具一律要求人工审批） |
| 正常预算 | 审批语义正常 | 不回归（同形态用例两态并列断言） |

全量 pytest（本分支 worktree，重定向落盘 `n2_full2.log` + `n2_full2_junit.xml`）：
**`2 failed, 890 passed, 1 skipped`（311.24s）**。两条 failed 均为**修复前既有红灯**
（`git stash` 掉本卡改动后在 `9cd9a9e` 树上逐字复现同一集合，见 §5）。

---

## 1. 根因（三段拼合才是问题）

1. `runtime/context_budget.py::fit_context`：工具 Schema 按**顺序**装入
   `tool_schema_tokens`（32K 窗口 → 4096 token），装不下的直接丢弃；
2. `runtime/service.py::_prepare`：内置 authoritative 工具 `specs = specs + authoritative`
   —— **追加在最后**，于是 MCP 工具目录一大（默认 `max_visible_tools=16`），
   `local_exec`（真实 Schema 成本 ≈128 token）被挤出 `specs`，
   再经 `allowed_names` 过滤后 `RunRequest.tool_specs` 里彻底没有它；
3. `runtime/flash_runner.py::_pending_approvals`：`_spec_for()` 找不到 →
   `{"read_only": False}` → `tool_risk_level()` 归一为 `business_write`；
   `ToolApprovalPolicy.required_risk()` 在 `write_authorized=True` 时对
   `business_write` 返回 `None` → **直通执行**。而 `write_authorized` 在
   「审批通过后的重放」路径上**天然为 True**（`ChannelRunContext.write_authorized`），
   所以每次人工批准之后的续跑都可能踩到这条免审路径。

## 2. 修复设计：风险判定与上下文预算**解耦**

原则：**预算只决定「模型能看见哪些工具 Schema」，审批门控只认服务端权威风险注册表。**

1. `RunRequest.tool_risk_registry: dict[str, str]`（`runtime/types.py`）——
   Runtime 在**裁剪之前**构造的「工具名 → 风险级」权威表，随请求下发给 Runner。
2. `runtime/service.py::_prepare`：
   - `untrimmed_specs = list(specs)` 在 `fit_context` 之前留档（含内置 authoritative
     替换后的定义）；
   - 注册表 = 裁剪前全量定义（payload 声明）+ MCP 发现结果的存储 `risk_level`
     （`risk_by_name`，含内置地板），逐名取 `highest_risk`；
   - `fit_context(..., pinned_tool_names=[内置 privileged 工具])`：内置 privileged
     工具 Schema **不再因预算被丢弃**（功能面：技能执行不会静默失效），
     超预算保留在 `stats.pinned_tools_kept` / `tool_schema_budget_exceeded` 如实记录；
   - 被裁掉的工具名进 `stats.dropped_tool_names`；若其权威风险是
     `business_write`/`privileged` → 记一条 WARN（INFO-5，运维可发现「能力消失」）。
3. `runtime/context_budget.py`：`fit_context(pinned_tool_names=...)` —— pinned 工具
   即使超预算也保留；新增 `dropped_tool_names` / `pinned_tools_kept` /
   `tool_schema_budget_exceeded` 三个 stats 字段（不改旧字段语义）。
4. `runtime/approvals.py`：
   - `authoritative_risk_level(name, *, registry, spec)`：注册表命中即用（取值非法 →
     `privileged`）；否则退回 `spec`；两者都无 → `privileged`（fail-closed）；
   - `tool_risk_level(None) → privileged`（工具定义整体缺失 ≠ business_write）；
   - `ToolApprovalPolicy.required_risk(..., risk_level=None)`：调用方可直接给权威风险级，
     `spec` 只用于兜底；非法取值 fail-closed 到 `privileged`。
5. `runtime/flash_runner.py::_pending_approvals`：风险级 = `authoritative_risk_level(
   registry, spec)`，若 spec 也在则取两者**较高者**（可见 Schema 绝不能把注册表降级）；
   spec 缺失且风险为审批级时记 WARN（`context budget trimmed?`），审批语义
   （call_id + 内容指纹 + 一次性消费，R2 MAJOR-N1）完全不变。

## 3. 改动文件

| 文件 | 改动 |
|---|---|
| `runtime/approvals.py` | `authoritative_risk_level()`、`tool_risk_level(None)=privileged`、`required_risk(risk_level=...)`、`__all__` |
| `runtime/context_budget.py` | `fit_context(pinned_tool_names=...)` + 裁剪 stats（`dropped_tool_names` 等） |
| `runtime/service.py` | 裁剪前留档、构造权威注册表、pinned 内置 privileged、被裁审批级工具 WARN、`RunRequest.tool_risk_registry` |
| `runtime/flash_runner.py` | `_pending_approvals` 改用权威注册表 + 取较高者 + 缺 spec WARN |
| `runtime/types.py` | `RunRequest.tool_risk_registry` |
| `tests/test_major_n2_risk_registry.py` | 新增 9 例：契约层 fail-closed、pin 行为、Runner 效果（极端/正常/无注册表）、`/v1/execute` 端到端两态 |

## 4. 证据

### 4.1 修复前后双树对照（同一探针，真实 `local_exec` 子进程 + 真实效果账本）

探针：`/opt/data/profiles/backend_dev/cache/scratch/probe_n2_before.py`
（`tool_specs=[]` = spec 被预算裁掉，`write_authorized=True` = 审批通过后的重放形态）。

```text
# before（9cd9a9e，git stash 掉本卡改动）
PROBE N2_before file_exists=True stop_reason=StopReason.COMPLETED pending=0
                 tool_results=[('local_exec', False, None)]
PROBE N2_before VERDICT=bug_reproduced (privileged executed without approval)

# after（本卡）
tool local_exec has no visible spec (context budget trimmed?) but authoritative risk is privileged
                 -> approval gate keeps privileged
PROBE N2_before file_exists=False stop_reason=StopReason.APPROVAL_REQUIRED pending=1 tool_results=[]
```

### 4.2 用例（`tests/test_major_n2_risk_registry.py`，9 passed）

- 契约层：注册表命中（缺失 spec 仍 privileged / business_write / read_only）、非法取值
  fail-closed、无注册表无 spec → privileged；策略层 `required_risk(None, risk_level=...)`
  在 `write_authorized=True` 下仍挂起，已批准内容（指纹一致且未消费）直通、换参再审。
- 预算层：`tool_schema_tokens=600` 时未 pin 的 `local_exec` 被裁（`dropped_tool_names`
  如实记录）；pin 后即使超预算仍保留（`pinned_tools_kept`）。
- Runner 效果层：真实 `fit_context` 裁剪（16 个大 Schema 挤出 `local_exec`）→
  `tool_specs` 为空 + 注册表 privileged → **零副作用 + APPROVAL_REQUIRED**；
  无注册表同样 fail-closed；正常预算（Schema 可见）同样挂起。
- `/v1/execute` 端到端（真实 runtime + 真实 `local_exec`，参数化极端/正常预算两态）：
  已批准的那条真实写出 `approved.txt`；模型随后发出的未批准调用**不执行**、
  `approval_required=true`、`pending[].risk_level=privileged`；
  且极端预算下 `local_exec` **仍在下发的 tools 里**（旧实现 `sent_tools=[]`）。

### 4.3 定向回归

`test_major_n2_risk_registry + test_context_budget + test_skill_exec_b1_major_fixes +
test_sec008_approval_call_binding + test_local_exec_skill_workspace +
test_audit_tool_chain_approval + test_fr012_no_duplicate_write` → **70 passed（35.56s）**。

### 4.4 全量 pytest（本分支 worktree）

日志：`/opt/data/profiles/backend_dev/cache/scratch/n2_full2.log`
（junitxml 同目录 `n2_full2_junit.xml`）：
`2 failed, 890 passed, 1 skipped in 311.24s`。

两条 failed 均为**修复前既有红灯**（`git stash` 掉本卡 `runtime/` 改动后在 `9cd9a9e` 树上
跑同一命令，FAILED 集合逐字相同，日志 `n2_baseline_known.log`）：

1. `test_openapi_contract_sync::…[/opt/data/projects/flash-agent/docs/contracts/openapi.json]`
   —— **项目级共享副本**超前（并行卡新增了 `/api/v1/confirmations*`、`runtime-tags` 等路由）；
   本卡未改任何路由/契约。仓库内副本 passed。
2. `test_bug_r3_001_provider_failure::test_end_to_end_provider_500_approval_failed_then_retry`
   —— R3 审查 INFO-3 已归因（`8ee55bb` 单跑同红），与本卡无关。

## 5. 契约与兼容

| 项 | 结论 |
|---|---|
| `/v1/execute` 请求/响应结构 | 未变（注册表是服务端内部构造，不采信客户端字段） |
| `RunRequest` | 新增可选字段 `tool_risk_registry`（默认空 dict）；旧调用方行为 = 「无注册表」，Runner 用 spec 兜底，仍保持 fail-closed |
| `fit_context` | 新增可选参数 `pinned_tool_names`（默认 None = 旧行为）；stats 只增不改 |
| `required_risk` | 新增可选关键字 `risk_level`；不传 = 旧逻辑 |
| 行为变化（有意，方向更安全） | 未知/未声明工具在有审批策略的执行里由「按 business_write 直通」改为「按 privileged 挂起」；极端预算下 `local_exec` 不再静默消失 |
| DB/Console/openapi/迁移 | 无改动 |

## 6. 本卡未处理（明确交接）

R3 报告其余项未动，请勿认为已修：MINOR-N1（同 `call_id` 不同指纹条目回放旧账本结果）、
MINOR-N2（审批回执不显示命令/参数）、MINOR-N3（终态成功回执缺 `executed_tools/run_status`）、
以及 R1/R2 结转项（`bash -lc` + `HOME` 劫持、`skill_workspace` 三项、`skill_files` 总量上限）。
