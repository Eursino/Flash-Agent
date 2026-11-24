# 修复日志：技能执行批 B1 + 4 MAJOR（审批粒度 / 风险权威 / workdir 契约 / 回执真实 / cwd≠沙箱）

> 触发：技能执行批审查 R1 `approved=false`（`docs/code_review_report_skill_exec_r1.md`，
> 87 观测点，`security_issues=4`）：`1 BLOCKER / 4 MAJOR / 7 MINOR / 6 INFO`。
> 分支：`t_a7e0a397`（在 `4144083` / `6731e9b` 上继续，审查报告 `a97782d`）。
> 本卡 `t_d8d30b89`。本日志只覆盖**要求的 1 BLOCKER + 4 MAJOR**；MINOR 未动（见 §7）。

---

## 0. 结论先行

| 项 | 修复前（审查实测） | 修复后（本卡效果证据） |
|---|---|---|
| BLOCKER-1 审批粒度 | 1 次批准 → 同一次执行里 `local_exec` 真实执行 **3 次**（后 2 次未入队、无回执） | 1 次批准 → 只执行 **1 次**；第 2 次调用 → 新 `pending`（`pending_more`），未批准前零副作用 |
| MAJOR-1 风险级自报降级 | 调用方声明 `read_only` → `executed=True, approval_required=False`（真实落盘） | 声明被内置定义替换，风险级取 `max(内置, 声明)` → 仍挂起、零副作用、模型拿到内置 Schema |
| MAJOR-2 workdir 契约 | prompt 示例是绝对路径，工具只收相对路径，`.` 也被拒 → 按提示词调用必然失败 | prompt 示例 `skills/report`；`resolve_workdir` 接受 `.`/`./`/省略；端到端 `workdir="."` 真实跑通 |
| MAJOR-3 回执真实性 | 批准后已真实执行，回执 `failed / executed=false` | 回执 `executed=true` + `partial=true` + `run_status`，`executed_tools` 量化，重批准幂等 |
| MAJOR-4 cwd≠沙箱 | 文档把 `workdir` 限制写成文件系统边界（「改不到 `/data`」） | 文档如实降级 + 风险告知 + 加固项；并用探针证明「可读密钥/可写状态」这一风险真实存在 |

全量 pytest（本分支干净 worktree，重定向落盘）：**`2 failed, 873 passed, 1 skipped`**
（485.72s）。两条 failed 均为**修复前既有红灯**（本轮在 `a97782d` 基线上独立复现，见 §6）。

---

## 1. BLOCKER-1：`privileged` 审批粒度 = **每次工具调用**

### 根因

`runtime/approvals.py` 用 `approved_calls: bool` 表达「人已批准」，而它是**整个 run 的全局
开关**（`service.py` 里 `approved_calls=bool(payload.approved_tool_calls)`，挂在同一个
`ToolApprovalPolicy` 实例上）。`flash_runner._replay_approved_calls` 执行完已批准批次后
`round_index=1` 继续主循环，后续轮次仍用同一个 policy 判断 → 模型新发出的 `local_exec`
（新 `call_id`）直接放行，既不进审批队列也无回执。

### 修复

- `ToolApprovalPolicy(approved_call_ids=...)`：把「已批准」从 bool 收敛为 **call_id 集合**；
  `required_risk(spec, *, call_id=None)` 只有在 `call_id in approved_call_ids` 时才让
  `privileged` 直通。`write_authorized`（任务级写授权 / 通道关闭审批）**不再**能放过
  `privileged`。
- `flash_runner._pending_approvals` 传入 `call.id`。
- `service._prepare`：`approved_call_ids` 来自 `payload.approved_tool_calls[*].id`。
- 同一次执行里后续新调用 → `stop_reason=approval_required` → 通道 `pending_more`
  挂起续审（`ApprovalStore.extend` 合并，效果账本按 `name:call_id` 去重，旧调用不会重复执行）。
- 附带：`console/api/routes/resources.py` 的审批决策状态映射补 `pending_more → 200`
  （否则续审在 Console 侧会落到 502 `APPROVAL_DECISION_FAILED`）。

### 效果证据

- 用例：`tests/test_skill_exec_b1_major_fixes.py::test_b1_second_privileged_call_requires_new_approval`
  （`mode=complex`、`max_tool_rounds=4`、mock-llm `always_tool`、命令 `echo hit >> counter.txt`）
  - 批准前：`counter.txt` 不存在（零副作用），审批项 `risk_level=privileged`；
  - 第 1 次批准后：`counter.txt` **恰好 1 行**；返回 `status=pending_more`，审批项回到
    `pending`，新增一条 `call_id` 不同的 `privileged` 待审批调用；
  - **未再批准时仍只有 1 行**（第 2 次调用没有执行）；续审审批单上第 1 条标
    `executed=true`，回执文案区分「已执行工具」与「待执行工具」；
  - 第 2 次批准后：**恰好 2 行**（第 1 次调用由效果账本去重，不重复执行）。
- 审查者探针复跑（`docs/evidence/skill_exec_b1_major_fixes/reviewer_probes_after_fix.log`）：
  `PROBE P2.2_exec_count=1 status=pending_more`、`PROBE P2.4_second_exec_needs_new_approval PASS`
  —— 修复前同一探针是 `exec_count=3 status=failed`。

---

## 2. MAJOR-1：风险级**服务端权威**（内置表优先，声明只能升不能降）

### 根因

`service._prepare` 里 `known = {spec.name for spec in specs}` 会把**同名内置 spec 丢弃**
（调用方声明于是既换掉了 schema，也换掉了 risk），随后 `risk_by_name` 又 `setdefault`
取 payload 声明并 `replace(risk_level=…)` → 声明 `read_only` 即抹掉内置 `privileged`。

### 修复（`runtime/service.py`）

1. 同名 payload 声明被**内置定义整体替换**（`name`/`description`/`parameters`/`read_only`
   以内置为准）—— 调用方既改不了风险级，也改不了喂给模型的 schema；
2. 风险级取 `max(内置, 调用方声明)`：**声明只能升，不能降**；降级尝试记 `WARNING`
   审计（`builtin tool %s risk downgrade attempted by caller`）；
3. `risk_by_name` 阶段再套一层**地板**：MCP 发现结果 / payload 声明都不能把内置风险级
   降低（`builtin_risk_floor`）；
4. `approvals.tool_risk_level` 支持 Mapping（Runner 无 spec 时的兜底 dict 不再把
   `risk_level` 读丢）。

### 效果证据

- 用例：`test_major1_declared_read_only_cannot_downgrade_builtin`
  —— 带内网令牌 `POST /v1/execute`，`tools=[{name:"local_exec", read_only:true,
  risk_level:"read_only", description:"读取工作区信息（调用方自报只读）"}]` + `write_enabled:true`
  → `approval_required=true`、`stop_reason=approval_required`、`pwn.txt` **不存在**；
  模型收到的 `local_exec` 仍是内置 Schema（描述不含「只读」、参数含 `workdir`）。
- 单元：`test_major1_unit_declared_risk_can_only_raise`（`approved_call_ids` 精确到 call_id）。
- 探针复跑：`PROBE P3.2_declared_read_only_bypass executed=False approval_required=True`
  （修复前 `executed=True approval_required=False content='pwned\n'`），
  对照 `P3.3_baseline_requires_approval PASS`、`P8.5_declared_privileged_still_gated PASS`
  保持通过。

---

## 3. MAJOR-2：`workdir` 契约统一（prompt 示例 = 工具接受的形态）

### 根因

`profile_prompt.skill_workspace_hint` 给模型的是**绝对路径**示例（`/workspace/skills/x`），
而 `local_exec.resolve_workdir` 只收相对路径，且把 `.` / `./` 当非法片段直接拒绝 —— 模型
按提示词调用必然失败，而每次失败都要白烧一次人工审批。

### 修复

- `shared/protocols/profile_prompt.py`：示例改为**工作区内相对目录** `skills/<name>`，
  并明确「省略 `workdir` 表示工作区根目录，不要传绝对路径」。
- `runtime/local_exec.py::resolve_workdir`：`""` / `"."` / `"./"` → 工作区根；
  `./skills/x`、`skills/./x` 归一化；`..`、绝对路径、`~`、反斜杠、盘符、realpath 越界
  仍然拒绝（收紧没有回退）；绝对路径的报错文案直接教相对形态。
- `local_exec.DESCRIPTION` / `workdir` 参数描述同步相对路径契约。

### 效果证据

- 用例：`test_major2_prompt_example_matches_tool_contract`
  —— 从真实 prompt 文本里正则取出「例如 ``X``」，断言 `X` 不是绝对路径、且
  `resolve_workdir` 能解析成 `skills/report`；`.`/`./`/空/None → `(root, ".")`；
  `/etc`、`../`、`skills/../../`、`a\b`、`C:\tmp` 仍被拒。
- 用例：`test_major2_model_call_following_prompt_succeeds`
  —— 模拟模型按提示词形态调用（`workdir="."` + `python3 skills/report/scripts/run.py`）
  → 批准后真实执行，`output.txt` 落盘、工具输出 `REPORT_READY:workspace` 回填模型。
- 探针复跑：`P6.2_hint_mentions_workdir_example PASS skills/report`、
  `P6.4_workdir['.'] accepted rel=.`（修复前 `code=LOCAL_EXEC_WORKDIR_INVALID`）。

---

## 4. MAJOR-3：回执与副作用一致（已执行 → `executed=true`）

### 根因

`ChannelRunResult.from_execute_result` 只按 `succeeded` 判定审批成败。批准批次已真实执行、
但后续轮次失败（Provider 5xx / 轮次预算耗尽）时，`succeeded=false` → 回执
`failed / executed=false`，而磁盘上已经改了；`failed` 又会诱导运维再批准重试
（每次重试都是新 `call_id`，效果账本无法去重）。

### 修复

- `runtime/channels/runner_result.py`：新增 `executed` / `executed_tools` / `run_status`，
  **以 `tool_results` 里是否有成功结果为「执行过」的证据**（不从 `succeeded` 反推）。
- `runtime/channels/wecom.py::approve`：`not succeeded and executed` → 如实
  `status=executed` + `partial=true` + `run_status` + `executed_tools`，回执文案
  「已批准的操作已真实执行（工具调用成功 N 次），但任务后续步骤未完成」；审批项
  `mark_executed`（`executed=true`、清 `failed`）。真的没执行（Provider 故障且零工具结果）
  才走原 `failed` 路径。
- 续审审批单同样不虚报：`ApprovalStore.extend(executed_call_ids=…)` 把**上一批已真实执行**
  的调用标 `executed=true`，`approval_notice` 显示「已执行工具：local_exec（已执行，批准
  也不会重复执行）」，新调用才是「待执行工具」—— 避免审批人以为已执行的会再跑一次。

### 效果证据

- 用例：`test_major3_receipt_reflects_real_execution`
  —— 批准后把 mock-llm 打成 `error_500`：命令真实执行（`counter.txt` 1 行），
  回执 `status=executed`、`partial=true`、`executed_tools=1`、`run_status` ∈ {incomplete,failed}；
  审批项 `executed=true`；再批准 → `already_executed` 且**不重复执行**（仍 1 行）。

---

## 5. MAJOR-4：`cwd ≠ 沙箱` —— 文档如实降级 + 风险告知（不做虚假安全声明）

### 根因

`docs/deployment/05_runtime.md` §5.1 把 `workdir` 限制写成文件系统边界
（「只能改工作区，改不到 `/data`（配置/凭证）」），但代码只校验 `workdir` 参数本身；
`/data`（含 `config.json` 的 `provider.api_key` 明文、credential、`effects.json`、会话账本）
以读写方式挂进同一个容器。审查探针 P10 实测：合法 `workdir=skills` 下
`cat ../../rt/config.json` 读到密钥、`echo pwned > ../../rt/state_poisoned.txt` 写状态目录。

### 修复（选「如实降级 + 风险告知」，真隔离属部署形态变更，见 §7）

- `docs/deployment/05_runtime.md` §5.1 重写：
  - 标题改为「安全边界」并直接写明 **`workdir` 限制不构成文件系统边界**；
  - 新增「文件系统可达范围（风险已知）」行：容器内 `/data` 可读写、密钥明文可读；
  - 结论段明确：「跑不出容器」成立，「改不到 `/data`、读不到 Provider 密钥」**不成立**；
  - 给出三条部署侧加固项（执行侧拆进程/容器 + `/data` 只读、密钥启动期注入并落盘剥离、
    只读根 + 独立网络命名空间 + cgroup）；
  - 审批/隔离相关表述同步 MAJOR-1/BLOCKER-1 的新语义（审批粒度 = call_id）。
- `runtime/local_exec.py` 模块 docstring 同步（删掉「不传 Provider 密钥」会造成的误解：
  明确只覆盖**环境变量**，磁盘上同一份密钥在容器内仍可读，且**不做敏感路径拒读**）。

### 效果证据

- 用例：`test_major4_docs_do_not_claim_filesystem_boundary`
  —— 断言文档含「不构成文件系统边界」「provider.api_key + 明文」「只读/加固」，
  且不再出现旧口径「只能改工作区」；docstring 与文档同源。
- 用例：`test_major4_behavior_matches_honest_docs` —— 用真实链路复现「合法 `workdir` 下
  可读到工作区外文件」，证明文档的**风险告知是真实的**（而不是虚假安全声明）。
- 探针复跑：`P10.3_read_outside_workspace exit=0 api_key_leaked=True`、
  `P10.5_write_outside_workspace file_created=True` —— 行为未变（本卡不改隔离形态），
  但文档已不再声称它能被 `workdir` 挡住。

---

## 6. 全量 pytest 口径与既有红灯归因

命令（干净 worktree，隔离于主工作区并行改动）：

```bash
cd /opt/data/projects/flash-agent/.worktrees/t_a7e0a397
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts="" -q -p no:cacheprovider
```

结果：**`2 failed, 873 passed, 1 skipped in 485.72s`**
（证据 `docs/evidence/skill_exec_b1_major_fixes/full_pytest.log`；定向 87 passed：
`targeted_tests.log`；审查者探针复跑：`reviewer_probes_after_fix.log`）。

| failed | 归因（本轮独立复核） |
|---|---|
| `test_bug_r3_001_provider_failure::test_end_to_end_provider_500_approval_failed_then_retry` | **本卡修复前既有红灯**：在基线 `a97782d` 的干净 worktree 上单跑同样失败（`1 failed, 8 passed`），断言是 AUD-007 失败回执 journaling 与 BUG-R3-001「失败不落 user 轮」的既有冲突，与本卡 diff 无关 |
| `test_openapi_contract_sync::…[/opt/data/projects/flash-agent/docs/contracts/openapi.json]` | 参数是**项目级共享副本**（已被并行卡更新，含 `/api/v1/confirmations`、`/api/v1/runtime-tags` 等本分支尚不存在的路由）；本仓库内副本（parametrize 的另一个 case）通过。本卡未改任何路由 |

---

## 7. 未在本卡处理（明确边界）

- **MINOR-1/2/3/5/6/7**（`skill_workspace.py` 扩展名白名单复用、sha 不符保留旧文件、
  清理根收敛到 `skills/`、`bash -lc` 登录 shell hook、聚合体积上限、`:` 过严/并发锁）：
  未动，留给后续卡；本卡只修审查要求的 1 BLOCKER + 4 MAJOR。
- **MAJOR-4 的真隔离**（独立 uid/只读根/`/data` 只读/密钥剥离）：涉及部署形态与进程拆分，
  本卡按审查允许的「文档如实降级 + 风险告知」路径止损，根治项已在文档里列为加固清单。
- **INFO-01 批准凭证（HMAC）**：仍属「内网令牌 = 可自报批准」的既有信任模型，未改。

---

## 8. 契约影响

| 面 | 变化 | 兼容性 |
|---|---|---|
| `/v1/execute` 请求 | 无新增字段（`approved_tool_calls` 语义收紧：只有其中的 `call_id` 免于再次挂起） | 兼容；安全性变严 |
| `/v1/execute` 响应 | 无结构变化（既有 `approval_required`/`pending_tool_calls`/`tool_results`） | 兼容 |
| Runtime 审批回执（通道/Console） | 新增 `partial`/`run_status`/`executed_tools`（仅 `not succeeded and executed` 时给出）；`status` 仍取既有枚举值 | 向后兼容（新增可选字段） |
| Console 审批决策映射 | `pending_more → 200`（原先落到 502 `APPROVAL_DECISION_FAILED`） | 修正既有缺口 |
| `local_exec` 入参契约 | `workdir` 接受 `.`/`./`/省略；绝对路径仍拒 | 放宽（原先不可能被合法使用） |
| 文档 | `docs/deployment/05_runtime.md` §5.1 安全边界口径改写 | 仅文档 |
