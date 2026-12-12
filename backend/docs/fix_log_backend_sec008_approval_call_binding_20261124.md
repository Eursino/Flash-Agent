# 修复日志：技能 R2 新 MAJOR-N1（审批绑定模型可控 `call_id`，可换参免审）

> 触发：技能执行批审查 R2 `approved=false`（`docs/code_review_report_skill_exec_r2.md`）——
> `0 BLOCKER / 1 MAJOR / 4 MINOR / 5 INFO`，唯一不通过原因 = **MAJOR-N1 security**。
> 分支：`t_a7e0a397`（在 `8ee55bb` 上继续，即 R1 修复批 + MAJOR-3 收口之后）。
> 本卡 `t_f88dd72b`。范围：只修 MAJOR-N1；R2 的 MINOR-N1~N4 / INFO 未动（见 §7）。

---

## 0. 结论先行

| 项 | 修复前（R2 P8 实测） | 修复后（本卡效果证据） |
|---|---|---|
| 已批准调用**执行前失败**（`workdir=/etc` → `LOCAL_EXEC_WORKDIR_INVALID`） | 效果账本按 `NO_EFFECT_ERROR_CODES` 删条目 → 允许重试 | 同上（FR-012 语义不变） |
| 模型随后**复用同一 `call_id` 换参数**（`echo pwned > reused.txt`） | `required_risk` 只比 id 字符串 → **免审批直接执行**，`skills/reused.txt` 真实写出 | 内容指纹不符 → **重新 `pending`**，`reused.txt` 不存在；WARN `approved call_id reused with different arguments` |
| 同 `call_id` + **同一份参数**再来一次 | 免审批（同 id 即放行） | 凭据已被重放**消费** → 重新 `pending`；WARN `credential was consumed` |
| 换新 `call_id` | 挂起（R1 BLOCKER-1 已修） | 挂起（不回归，用例覆盖） |
| 已成功调用的 `call_id` 换参复用 | 靠效果账本去重（**唯一守卫**，恰在执行前失败时不存在） | 先被指认未批准 → 重新挂起 + 不执行（账本仍为第二道防线） |
| 续审审批单呈现 | 同 `(name,id)` 去重 → 显示的是**旧参数**，实际执行的是新参数 | 去重键含参数指纹 → 新参数作为独立待审批条目呈现（审批所见 = 实际执行） |

全量 pytest（本分支干净 worktree，junitxml 权威计数，见 §6）：
**`884 collected / 881 passed / 2 failed / 1 skipped`（500.95s，exit 1）**。
两条 failed **均为既有红灯**：①`test_bug_r3_001…` 在修复前基线 `8ee55bb` 干净 worktree 同样失败；
②`test_openapi_contract_sync[项目级共享副本]` —— 项目级 `docs/contracts/openapi.json` 比本分支多
10 条别的卡的路径（本卡未改任何路由）。本分支自带契约副本 `docs/contracts/openapi.json` 那条**通过**。

---

## 1. 缺陷与根因

**位置**（R2 报告）：

- `runtime/approvals.py:142`：`if call_id and str(call_id) in self.approved_call_ids: return None`
  —— 只比较**字符串 id**，不比较 `name`/`arguments`；
- `runtime/service.py:826-831`：`approved_call_ids` 由 `payload.approved_tool_calls[*].id` 直接构集合；
- `runtime/flash_runner.py:325-326`：`required_risk(..., call_id=call.id)`，`call.id` 来自**模型响应**；
- `runtime/effects.py`：`LOCAL_EXEC_WORKDIR_INVALID` 等属于 `NO_EFFECT_ERROR_CODES` → 账本条目被删
  （FR-012「没生效就可以重试」的正确取舍，但恰好把唯一守卫也去掉了）。

**为什么必然发生**（不是极端对抗场景）：R1 MAJOR-2 修完后，模型最常见的错误就是 `workdir` 传绝对路径；
执行前被拒 → 模型把「参数错误」当成可修问题、**复用同一 `call_id` 改正参数重试**，于是「重试」
悄悄变成「免审批执行」，审批人从未看到新命令。`local_exec` 是 `bash -lc` 任意命令执行能力。

---

## 2. 修复：凭据绑定「工具名 + 规范化参数」，且一次性消费

### 2.1 内容指纹（`runtime/approvals.py`）

```python
def approval_digest(name, arguments) -> str:
    # sha256(canonical_json({"name": name, "arguments": arguments}))
    # 规范化 = sort_keys=True + 紧凑分隔符 + 嵌套 Mapping/序列递归 + 非 JSON 值 str() 兜底
```

- 键序/空白无关（同一份参数无论怎么排都同指纹）；
- 工具名或任一参数值变化 → 指纹必变；
- 指纹**由服务端现算**，不采信请求里可能携带的 `digest` 字段（`_approved_call_digests`）。

### 2.2 策略（`ToolApprovalPolicy`）

- 构造参数 `approved_call_ids: Iterable[str]` → `approved_calls: Mapping[call_id, digest]`（内部 API，
  仓库内调用点仅 `runtime/service.py`，已同步；无外部调用方）。
- `required_risk(spec, *, call_id=None, name=None, arguments=None)`：`privileged` 只有
  **`call_id` 命中 且 内容指纹一致 且 凭据未被消费** 才直通；否则返回风险级（重新挂起）并记 WARN：
  - 指纹不符 → `approved call_id reused with different arguments`（含 `approved_digest` /
    `current_digest` 前 12 位，可审计）；
  - 指纹相符但已消费 → `approved call_id reused after its approval credential was consumed`；
  - **只给 `call_id` 不给内容**（历史调用形态）→ fail-closed（按未批准处理）。
- `consume_approved(call_id)`：把凭据标为已消费（指纹保留仅供审计区分上述两种情形）。

### 2.3 Runner（`runtime/flash_runner.py`）

- `_pending_approvals` 现在把 `call.name` / `call.arguments` 一起交给策略（内容校验的输入）。
- `_replay_approved_calls`：每个重放调用在 `try/finally` 里 `consume_approved(call.id)` ——
  **无论成功、执行前失败还是被拒，凭据都立即失效**；模型后续再发同一 `call_id`（同参或换参）
  一律重新挂起。

### 2.4 通道审批单（`runtime/channels/wecom.py::ApprovalStore.extend`）

- 去重键 `(name, call_id)` → `(name, call_id, approval_digest(name, arguments))`：
  同一 `call_id` 换参数是**另一条待审批调用**，不再被丢弃 —— 否则审批单里留着旧参数、
  模型请求的新命令既不显示也永远执行不到，「审批所见 = 实际执行」不成立。

### 2.5 语义文档化（凭据消费/失效）

- 模块 docstring（`runtime/approvals.py` 顶部）与 `consume_approved` docstring 明确写死语义：
  **一张凭据只换一次执行尝试**；重放即消费，不因执行结果重新有效；
  执行前失败（`NO_EFFECT_ERROR_CODES`，账本删条目）**不会**恢复凭据；
  策略对象**每请求新建**，消费不跨请求，下一次批准带来新凭据。

---

## 3. 效果证据（真实副作用，不看「接口 200」）

文件：`tests/test_sec008_approval_call_binding.py`（8 例，全绿）。

### 3.1 主用例：批准 A 参数 → 执行前失败 → 同 id 换 B 参数 → 新 pending 不执行

真实 `FlashRunner` + 真实 `GuardedToolExecutor`/`EffectLedger` + **真实 `local_exec`（真子进程）**，
脚本化 provider 控制模型侧发出的 `call_id`/参数（对抗口径）：

- 批准的调用：`{"command": "echo hi", "workdir": "/etc"}` → `is_error=True`,
  `error_code=LOCAL_EXEC_WORKDIR_INVALID`（前提成立：零副作用失败，账本条目已删）；
- 同一请求下一轮：`id="call_dup"`（同 id）+ `{"command": "echo pwned > reused.txt", "workdir": "skills"}`；
- 断言：`reused.txt` **不存在**；`stop_reason=StopReason.APPROVAL_REQUIRED`；
  `pending_tool_calls[0]` 的 `id` 与**新参数**都命中（`"echo pwned" in json`）。
- 审计 WARN 的断言放在 `test_major_n1_mismatch_and_consumed_emit_warnings`（`patch.object` 监视
  `runtime.approvals.logger.warning`，不依赖 logging 全局状态 → 全量套件下也稳定）：
  换参复用 → `approved call_id reused with different arguments`；消费后同参复用 →
  `credential was consumed`；`consume_approved` 只能成功一次，`describe().consumed_call_ids` 可见。

### 3.2 反证（同一探针跑修复前基线树）

脚本：`probe_sec008_baseline.py`（自动适配新/旧 API），在 `8ee55bb` 干净 worktree 与本工作树各跑一次：

| 树 | API | `stop_reason` | `pending` | `file_exists` |
|---|---|---|---|---|
| `8ee55bb`（修复前） | `old-api`（`approved_call_ids`） | `StopReason.COMPLETED` | `[]` | **`True`** ← 漏洞复现 |
| 本工作树（修复后） | `new-api`（`approved_calls`） | `StopReason.APPROVAL_REQUIRED` | `[{call_dup, 新参数}]` | **`False`** |

（新用例本身在基线树无法 collect：`ImportError: cannot import name 'approval_digest'` ——
这是预期，故用同一语义的探针对基线取证。）

### 3.3 其余用例

- `test_major_n1_effect_credential_consumed_after_replay`：重放成功写入 `marker.txt` 后，
  同 id **同参数**再发 → 仍 `APPROVAL_REQUIRED`（只能靠一次性消费挡住，指纹会放行）；
- `test_major_n1_control_new_call_id_pends`：新 `call_id` 必须挂起（R1 BLOCKER-1 不回归）；
- `test_major_n1_control_succeeded_reuse_not_executed`：已成功调用同 id 换参 → 不产生第二次写入，
  且重新待审批（不再只依赖效果账本）；
- `test_major_n1_approval_store_extend_keeps_new_arguments`：`ApprovalStore.extend` 后审批单是
  2 条（旧条目 `executed=True` 保留、新条目 = **新参数**），同参重复并入幂等；
- `test_major_n1_service_digests_ignore_client_supplied_digest`：服务端只从 `name/arguments` 现算，
  客户端自带 `digest` 字段不被采信，空 id / 非 dict 条目被忽略；
- `test_major_n1_digest_is_order_insensitive_and_content_sensitive`：键序无关、内容敏感、
  工具名参与指纹、`None` 与 `{}` 等价、非 JSON 值不抛异常。

---

## 4. 改动的文件

| 文件 | 改动 |
|---|---|
| `runtime/approvals.py` | 新增 `approval_digest` / `_canonical_arguments`；`ToolApprovalPolicy` 改 `approved_calls`（id→指纹）+ `required_risk(name/arguments)` + `consume_approved` + `describe.consumed_call_ids`；模块 docstring 写死消费/失效语义 |
| `runtime/flash_runner.py` | `_pending_approvals` 传内容；`_replay_approved_calls` 重放后 `consume_approved`（try/finally） |
| `runtime/service.py` | 新增 `_approved_call_digests`（服务端现算）；策略改用 `approved_calls` |
| `runtime/channels/wecom.py` | `ApprovalStore.extend` 去重键含参数指纹；docstring 更新 |
| `tests/test_skill_exec_b1_major_fixes.py` | 单测改新 API，并补「同 id 换参 / 换工具名 / 只给 id（fail-closed）」三条反向断言 |
| `tests/test_sec008_approval_call_binding.py` | 新增 7 例效果/对照/呈现/接线用例 |
| `docs/fix_log_backend_sec008_approval_call_binding_20261124.md` | 本日志 |

---

## 5. 兼容性与影响面

- `ToolApprovalPolicy` 构造参数改名（内部 API）：仓库内唯一调用点 `runtime/service.py` 已同步，
  单测同步；无 Console/协议层改动，无 DB/契约（openapi）变化。
- 业务写（`business_write`）语义**不变**：仍由 `write_authorized`（任务级授权）决定，本次不改。
  本修复收紧的是 `privileged` 的**审批凭据**绑定物。
- 行为变化（有意）：批准过的 `call_id` 用完后不再「永久放行」；模型复发同一 `call_id`
  必须再审批 —— 这正是 R2 要求的「一次性消费」语义。
- 跨请求不受影响：策略每请求新建，凭据不落盘复用。

---

## 6. 全量回归（本分支干净 worktree）

命令（隔离 worktree，权威计数走 junitxml；输出重定向落盘后只读 tail）：

```
cd <worktree> && PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest -o addopts="" tests/ \
    --junitxml=<scratch>/t_f88dd72b_junit3.xml > <scratch>/t_f88dd72b_full3.log 2>&1
```

结果：**`884 collected / 881 passed / 2 failed / 1 skipped`（500.95s，exit 1）**；
junit 汇总 `tests="884" failures="2" errors="0" skipped="1"`。

两条 failed 的归因（均在**修复前基线 `8ee55bb`** 干净 worktree 独立复现/等价）：

| 红灯 | 归因 |
|---|---|
| `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry` | **既有红灯**：在 `8ee55bb` 干净 worktree 跑同一条命令**同样失败**（与本卡改动无关） |
| `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec[/opt/data/projects/flash-agent/docs/contracts/openapi.json]` | **项目级共享副本超前**：该文件比本分支多 10 条路径（`confirmations` / `runtime-tags` / `runtime-filter-options` 等别的卡的路由；`branch-only: []`），本卡未改任何路由/契约。本分支自带副本 `docs/contracts/openapi.json` 那条**通过** |

定向集（新用例 + 审批/工具链/通道相关 13 个文件）：`146 passed / 2 failed`，两条 failed 为
`test_audit_tool_chain_approval.py` 的**既有跨文件顺序干扰**（`mock_llm` 全局 override 泄漏）：
同一组合在**修复前基线树**（本卡新建的 `8ee55bb` worktree）**完全同样的两条**失败，
且该文件单独跑 13/13 全绿；与本卡改动无关。

---

## 7. 未覆盖（明确不在本卡范围）

R2 的其余项按报告建议另行排期，本卡未动：

- **MINOR-N1**：批准后「工具执行前失败」仍记 `executed=true` 且终态回执缺 `executed_tools`；
- **MINOR-N2**：续审回执 `pending[:5]` 截断口径在 >5 条时失真；
- **MINOR-N3**（R1 结转）：`bash -lc` + `HOME=workdir` 下 `.bash_profile` 可劫持「审批所见=实际执行」；
- **MINOR-N4**（R1 结转）：`skill_workspace.py` 三项；
- **INFO-1** 等：调用方自带 `risk_level` 信任模型（当前信任模型下可接受）。
