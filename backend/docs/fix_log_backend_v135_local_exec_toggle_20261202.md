# v1.3.5 [LOCAL-EXEC-TOGGLE-BE] 工程日志：`tools.local_exec.auto_approve` 免审批开关

- 卡：t_ad5ccbad（backend_dev）
- 分支：`v1.3.5/local-exec-toggle`（基 `v1.3.5/tools-allowed-default` @`04a6bd6`；未 push、main 未动）
- 代码提交：`e27e78a`（本文件随证据提交）
- 契约：`openapi.json` 113 paths md5 **42d6b6dfa492eb8512bd6fcdd460cb0d**（重导后与项目级/FE 快照三副本逐字一致；config_schema 不在 OpenAPI 导出面，故 md5 不变）
- config_schema 源文件 md5（供 FE 卡镜像对齐）：**0e2efd927a68504981fa162f33c79794**

## 1. 开关语义（最终口径）

| 配置写法 | `enabled` | `auto_approve` | 行为 |
|---|---|---|---|
| 缺键 | true | false | 每次调用人工审批（历史默认） |
| `"local_exec": true/false`（旧 boolean） | 原值 | false | 每次调用人工审批 / 禁用 |
| `{"enabled": true}` / `{}` | true | false | 每次调用人工审批 |
| `{"enabled": true, "auto_approve": true}` | true | true | **跳过审批挂起直接执行**；审计照常落盘且 `auto_approved=true` |
| `{"enabled": false, "auto_approve": true}` | false | false | 工具不下发、执行端拒绝（免审批无意义） |
| `auto_approve: "true"` / `1` / `enabled: "yes"` | — | false | fail-closed：schema 拒绝 + 运行时不视为开启 |

- 解析单一来源：`shared/protocols/config_schema.resolve_local_exec_settings()`；Console 校验与 Runtime 执行共用。
- 免审批集合只由**服务端生效配置**派生，`ToolApprovalPolicy(auto_approve_tools=...)` 只可能收到 `local_exec`；请求体无任何字段可写入该集合。
- 免审批只放宽「执行前挂起」：风险级仍 `privileged`、容器隔离不变、效果账本不变、审计不豁免。

## 2. 改动文件

| 文件 | 改动 |
|---|---|
| `shared/protocols/config_schema.py` | `tools.local_exec` 从 boolean 升级为 `anyOf[boolean, {enabled, auto_approve}]`；新增 `LocalExecSettings` + `resolve_local_exec_settings()`（三形态归一，严格布尔 fail-closed） |
| `runtime/local_exec.py` | `local_exec_enabled` 复用解析器；新增 `local_exec_auto_approve`；handler 接入审计（命令/workdir/退出码/输出摘要 + `auto_approved`），审计旁路失败不影响执行 |
| `runtime/approvals.py` | `ToolApprovalPolicy(auto_approve_tools=...)`：仅对集合内工具名跳过挂起；`describe()` 暴露集合 |
| `runtime/service.py` | `_prepare` 按生效配置派生免审批集合；`_local_tools` 每次 run 构造带审计上下文的 local_exec |
| `runtime/tool_audit.py` | 新增 `build_local_exec_event()`（TOOL_AUDIT 事件，走统一字段白名单） |
| `shared/protocols/tool_audit.py` | `SUPPORTED_TOOLS += local_exec`；事件字段新增 `command/workdir/exit_code/stdout_summary/stderr_summary/auto_approved`；`redact_secrets()` 凭据脱敏（Bearer / key=value / --flag value / URL） |
| `console/services/config_service.py` | 「工具不下发」告警改用同一解析器（对象写法 `{enabled:false}` 不再漏报） |
| `tests/test_v135_local_exec_auto_approve.py` | 15 条：schema 两形态/脏值、策略作用域、两态 e2e、其它 privileged 工具不受影响、旧 boolean 回归 |
| `docs/deployment/05_runtime.md` | §5.1 增「免审批开关」行与语义（部署侧可见） |

## 3. 证伪 before / after（真实 /v1/execute + 真实 local_exec 执行 + 真实审计）

探针：`probe_t_ad5ccbad_before_after.py`（mock LLM 请求 `local_exec`，命令落 `marker.txt`）。

**BEFORE（`04a6bd6`，未修）**

- 新对象配置无法启动：`STARTUP_SCHEMA_INVALID ... fields=tools/local_exec: {'enabled': True, 'auto_approve': True} is not of type 'boolean'` → 免审批开关不存在，不可能被绕过。
- 旧 boolean（`local_exec: true`）：
  `PROBE_RESULT {"approval_required": true, "pending": ["local_exec"], "tools_used": [], "marker_exists": false, "local_exec_audits": 0}` → 审批挂起，命令未执行。

**AFTER（`e27e78a`，已修）**

- `auto_approve: true`：
  `PROBE_RESULT {"approval_required": false, "pending": [], "tools_used": ["local_exec"], "marker_exists": true, "local_exec_audits": 1, "auto_approved": [true], "audit_command": ["echo executed-by-runtime > marker.txt && echo PROBE_OK"], "audit_exit": [0]}` → 直接执行 + 审计带 `auto_approved=true`。
- 旧 boolean（回归）：`{"approval_required": true, "pending": ["local_exec"], "marker_exists": false}` → 仍审批。

**变异（删除开关判断：`if False and call_name in auto_approve_tools`）**

- 探针：`PROBE_RESULT {"approval_required": true, "pending": ["local_exec"], "marker_exists": false, "local_exec_audits": 0}` → `PROBE_VERDICT FAIL (expect=auto)`（exit 1）。
- 定向测试：`test_auto_approve_policy_scope` + `test_auto_approve_runs_and_audits` **2 failed**。
- 变异 worktree 已删除（`mut/t_ad5ccbad` 分支本地残留，未 push，可忽略/由 lead 清理）。

## 4. 回归

- 定向（local_exec / tool_audit / approval 五套 / sec005 / sec008 / major_n2 / http catalog / 本卡新测）：
  **156 passed, 1 skipped**（27.99s）。
- 全量 PG（`scripts/test_matrix.sh postgres`）：
  **2680 passed / 8 skipped / 0 failed**（JUnit `tests=2688 failures=0 errors=0 skipped=8`，1480.90s），证据 `docs/evidence/v135_local_exec_toggle/postgres_matrix.xml`。

## 5. 安全复核

- 凭据 0 明文：命令与输出摘要经 `redact_secrets()` 双重脱敏（Runtime 构造 + Console 入站 `normalize_event`）；e2e 断言 `API_KEY=***`、明文 secret 不在事件 JSON 中。
- 作用域：策略层与 e2e 双重证明 `http_request_write` 在 `auto_approve` 开启时仍 `approval_required=true`、pending=`privileged`。
- 请求体不可自证：免审批集合只来自 `runtime_store.effective_config()`。
- 审计不可被关：handler 每条路径（成功/参数错误/超时/禁用）都尝试落 TOOL_AUDIT；审计失败只 WARN。
- 已知限制（如实记录）：Console 落库 action 仍沿用既有 `tool.http_request`（`AUDIT_ACTION` 常量），`local_exec` 事件以 `target_id=local_exec` 区分；改 action 会牵动审计查询/FE 过滤，超出本卡范围。
