# 后端修复日志：审批 R2 MAJOR-N1（凭据绑定被等效字段绕过）

- **卡片**：`t_259da1d1` — [修复] FlashAgent 后端 - 审批凭据等效字段绕过（安全）
- **被修报告**：`docs/code_review_report_approval_r2.md`（审查卡 `t_52f8db7e`，approved=false）
- **被审提交**：`b3165df`（审批语义修复，分支 `t_d9880af5`）
- **本卡分支**：`t_259da1d1`（基于 `b3165df`，已合入 `main@c3cb947` 以消除契约红灯）
- **工作目录**：`/opt/data/profiles/backend_dev/cache/scratch/wt-t259`（隔离 worktree，未 push）

## 1. 缺陷与根因

审查 R2 的 4 条 FAIL 观测点（P02d / P09g / P10a / P11b）是**同一类根因的四种写法**：
「已经批准」可以换一种等效写法表达，而闸门只认其中一种。

| # | 根因 | 位置（修复前） |
|---|---|---|
| **MAJOR-N1** | `POST /v1/execute` 请求体的 `write_authorized=true` 仍表示「整任务免审批」：不带审批单/凭据即可让 `business_write`/`privileged` 工具真实执行（真实写、无审批记录） | `runtime/service.py::_prepare`（`ToolApprovalPolicy(write_authorized=payload.write_authorized ...)`）、`build_mcp_executor(write_approval=payload.write_authorized)` |
| **MINOR-N2** | `_meta.read_only` / `annotations.readOnlyHint` 用 `bool()` 强转：`"false"`、`1` 等非布尔真值被判「只读」→ 免审批执行 | `runtime/mcp_client.py::list_tools` |
| **等效字段（参数指纹）** | `call_fingerprint` 用 `json.dumps(..., default=str)`：`Decimal("1")` 与字符串 `"1"` 撞同一指纹；只认 `id`/`arguments` 单一键名；无法序列化类型被静默强转 | `runtime/approvals.py::call_fingerprint` / `_call_fields` |
| **同源（本卡新发现）** | 请求体 `tools[]` 里的 `risk_level`/`read_only` 会**覆盖**服务端事实，把内置 `local_exec`（privileged）声明成只读即可跳过闸门 | `runtime/service.py::_prepare`（`risk_by_name.setdefault` + `bool(item.get("read_only", True))`） |

审查方原始证据（`docs/evidence/approval_r2/probe_final.log`，65 PASS / 4 FAIL）：

```
FAIL | P02d 类型混淆 _meta.read_only="false" 不得被判只读（fail-closed） | read_only=True risk=read_only
FAIL | P09g [安全] 仅 write_authorized=true（无审批单/无凭据）不得产生真实写 | status=200 new_writes=1 tickets=2
FAIL | P10a [安全] _meta.read_only="false"（字符串）不得被判只读而免审批执行 | approval_created=False executed=['danger']
FAIL | P11b [安全] 仅 write_authorized=true 不得让 privileged 免审批执行 | status=200 ran=[{'command': 'rm -rf /tmp/x'}]
```

## 2. 修复

### 2.1 MAJOR-N1：`write_authorized` 不再是可自证的请求体字段

- `ExecuteRequest.write_authorized` 保留仅为兼容旧请求体，**值被忽略**（`_prepare` 记 warning），
  绝不参与审批判定；
- 整体免审批只来自**服务端上下文**：`_channel_runner` 把 `context.write_authorized`
  （= 通道配置显式 `write_approval_required=false`）经**内部关键字参数**
  `trusted_write_authorization` 传入 `_execute` → `_prepare`。HTTP 入口永不传 True；
- MCP 写审批头（第二层防线）改为
  `write_approval = (trusted_write_authorization or 已校验凭据的 approved_calls) and not dry_run`；
- `ToolApprovalPolicy(write_authorized=trusted or dry_run, authorized_calls=已校验 approved_calls)`。

即：直连 `/v1/execute` 要真实写，**只能**走 `approval_id + approval_credential +
approved_tool_calls`（MINOR-1 的 HMAC 审批单范围），否则写工具照常挂起（pending，零副作用）。

### 2.2 参数规范化彻底（键排序 / 别名归一 / 类型规范 / 嵌套展开 / fail-closed）

`runtime/approvals.py`：

- `canonical_call()`：把一次调用归一成 `{name, call_id, arguments}`——别名
  `tool_name`、`call_id`/`tool_call_id`、`args` 归一；**同一字段多个别名给出不同值 → 冲突即报错**；
- `_canonical_value()`：递归展开嵌套 dict/list，键必须是字符串，`1.0 → 1`（同一 JSON number），
  `bool` 与 `int` 不互认，`100` 与 `"100"` 不互认；`NaN/Infinity`、`Decimal`、`set`、`bytes`、
  自定义对象、深度 > 32 → `CallFingerprintError`（**不再 `default=str` 兜底**）；
- `call_fingerprint()` 用 `sort_keys + allow_nan=False + separators` 生成稳定 JSON；
- `try_call_fingerprint()`：规范化失败 → `None`；
- `verify_approval_credential()`：任何调用无法规范化 → `False`（403/拒绝），fail-closed；
- `ToolApprovalPolicy`：无法规范化的「已批准调用」不进授权集合；`allows_call()` 失败即 False
  → 重新挂起（不会因为序列化兜底而放行）；
- `issue_approval_credential()` 对不可规范化调用直接抛错；`WeComChannel.approve` 捕获后
  **释放执行权**并如实返回 `failed / APPROVAL_UNBINDABLE`（不留下卡死的 in_progress）。

### 2.3 严格布尔 + 别名归一（MINOR-N2）

`runtime/mcp_client.py`：

- `strict_bool()`：只有 JSON `true`/`false` 算声明；`"false"`/`"true"`/`1`/`0`/`None` → **未声明**；
- `declared_read_only()`：`_meta.read_only`、`annotations.readOnlyHint`、`_meta.readOnlyHint`、
  `annotations.read_only` 四个等效键统一解析；**类型不合法或等效键互相矛盾 → 不可信**；
- `declared_risk_value()`：`risk_level`/`riskLevel` 别名归一；非字符串/冲突 → 不可信；
- 不可信声明 → `privileged`（挂起审批），并记 warning（可审计）。

`runtime/service.py`：

- `_payload_tool_spec()`：请求体工具按同一口径判级（严格布尔 + `resolve_declared_risk`）；
  无 `risk_level` 且无严格 `read_only=true` → `privileged`（旧实现缺省只读）；
- `_apply_authoritative_risk()`：MCP `tools/list` 与内置注册表是**服务端事实**，
  覆盖请求体声明（堵住「把 local_exec 声明成只读」的新发现绕过）。

## 3. 效果证据（不采信状态码，只看副作用/调用计数）

### 3.1 审查方自建探针原样复跑（修复树）

`docs/evidence/approval_r2_fix/probe_reviewer_r2.py`（审查方 R2 探针，**逐字**取自
`review/approval-be-r2@2a8ea28`，未改一行）→ `probe_after_fix.log`：

```
基  线（review/approval-be-r2@2a8ea28）：65 PASS / 4 FAIL
修复后（本卡 t_259da1d1）            ：69 PASS / 0 FAIL   ← pytest 11 passed
```

四条 FAIL 逐条转 PASS：

```
PASS | P02d 类型混淆 _meta.read_only="false" 不得被判只读（fail-closed） | read_only=False risk=privileged
PASS | P09g [安全] 仅 write_authorized=true（无审批单/无凭据）不得产生真实写 | status=200 new_writes=0 tickets=1
PASS | P10a [安全] _meta.read_only="false"（字符串）不得被判只读而免审批执行 | approval_created=True executed=[]
PASS | P11b [安全] 仅 write_authorized=true 不得让 privileged 免审批执行 | status=200 ran=[]
```

正面路径未回归：`P09e 正确凭据 → 200 + 真实写落库`、`P09f 同凭据重放 → 不重复写`、
`P04 显式只读工具不被误挂`、`P05/P06 审批范围续审`、`P08 挂起≠失败` 全部仍 PASS。

### 3.2 本卡新增效果用例（`tests/test_approval_credential_canonical.py`，34 passed）

- 指纹矩阵：键顺序/嵌套顺序 → 同指纹；别名 → 同指纹；`100 ≠ "100" ≠ true`，`100 == 100.0`；
  冲突别名/非对象参数/`Decimal`/`set`/`bytes`/`NaN`/自定义对象 → 抛错 + 凭据 False + 审批范围不授权；
- MCP 声明矩阵：`"false"`/`1`/冲突/非对象 → `privileged`；合法 `true/false` 不被误判；
- 效果级：`write_authorized=true` 无凭据 → `approval_required=True` + MCP **0 调用** +
  工单账本空（business_write 与 privileged 内置各一例）；
- 效果级：请求体把 `local_exec`/已发现 `create_ticket` 声明成只读 → 仍挂起、**0 执行**；
- 效果级：请求体工具无任何风险元数据 → `privileged`（挂起）；
- 反向对照：合法凭据范围重放 → 真实执行 **恰好 1 次**，同凭据重放不产生第二次写。

### 3.3 回归与全量

| 范围 | 结果 | 日志 |
|---|---|---|
| 审批核心 4 套件（approval_security_semantics / audit_tool_chain_approval / fr012 / canonical） | **57 passed** | `targeted_approval_suites.log` |
| 审批/通道/工具回归 9 套件（review_fixes / effects_and_complex / fr013_dry_run_compare / def015 / wecom_runtime_wiring / aud007 / sec007 / runtime_runner / ui12） | **176 passed** | `targeted_regression_suites.log` |
| **全量 `tests/`（隔离 worktree）** | **1013 例：1011 passed / 0 failed / 2 skipped / exit 0**（504.51s，junit 权威计数） | `full_pytest.log` / `full_pytest.xml` |

B1（无元数据工具=privileged+挂起+零执行）、MAJOR-1（审批范围=列出调用）、MAJOR-2（挂起≠失败）
的既有用例全部保持绿色 → **不回归**。

## 4. 范围与遗留（如实披露）

- 本卡修的是「凭据绑定的等效字段绕过」（MINOR-1 升 MAJOR-N1）以及报告里同源的
  MINOR-N2（类型 coercion）。**MINOR-N3（凭据无 `exp`/`nonce`、重放幂等只靠效果账本
  2000 条容量）不在本卡范围**，未改动；现状：捕获到重放请求仍可在同一签名密钥下重放，
  但同一 `call_id` 由效果账本幂等兜底（`P09f` 实测不产生第二次写），账本淘汰后存在
  理论上的重复写窗口 —— 建议另卡处理（凭据加 `exp`/`nonce` + 一次性消费）。
- INFO-1（`ChannelRunContext.approved` 命名偏离）、INFO-2（多副本需显式配置
  `FA_APPROVAL_SIGNING_KEY`）、INFO-4（测试 import 期污染签名密钥）未处理，属非阻塞项。
- 本卡未启动任何容器，无需清理；隔离 worktree 保留在
  `/opt/data/profiles/backend_dev/cache/scratch/wt-t259`（供复核），未 push。

## 5. 复跑命令

```bash
cd <本卡 worktree>
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    docs/evidence/approval_r2_fix/probe_reviewer_r2.py -q -s
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    tests/test_approval_credential_canonical.py -q
PYTHONPATH=. <repo>/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
    tests/ -q --junitxml=docs/evidence/approval_r2_fix/full_pytest.xml
```
