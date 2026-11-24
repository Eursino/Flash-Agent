# 修复日志：技能制品落盘 + 本地执行工具 local_exec（t_a7e0a397）

> 触发：人类实测「runtime 无本地执行权限/工具，技能写了也用不了」。
> lead 核实：`runtime/tool_runtime.py` 只有 `McpToolExecutor`（MCP 路由），没有本地
> exec；技能只作为 `system_prompt` 文本注入（Profile 批），模型读到「运行 scripts/x.py」
> 也没有任何执行手段。
>
> 本卡把缺口的**两半**都补上：技能**制品**（含脚本文件）真正落盘到工作区，以及一个
> 带人工审批的内置工具 `local_exec` 真正能执行它们 —— 形成
> 「SKILL.md 指示 → 模型调 local_exec → 人工审批 → 容器内执行 → 输出回对话」的闭环。

---

## 1. 缺陷定位（修复前）

| 断点 | 事实（修复前） |
|---|---|
| 技能制品 | 只有 `skills/<name>/SKILL.md` 参与内联；脚本文件无法上传（`SKILL` kind 仅允许 `.md`），上传了也没有下发通道 |
| 落盘 | Runtime 没有任何「把 profile 文件写到工作区」的代码；`/workspace` 只用于入站媒体与出站媒体 |
| 执行 | `build_tool_executor` 只有 MCP 路由 + `MappingToolExecutor`；内置工具注册表为空，`local_exec` 不存在 |
| 闭环 | SKILL.md 里的「运行 scripts/x.py」对模型不可执行；`system_prompt` 也没有告诉模型脚本落在哪里 |

---

## 2. 修复内容

### 2.1 技能制品：上传约束扩展（SEC-008 / ME-003）

`shared/protocols/skill_artifacts.py`（新）是 Console 与 Runtime 共用的单一约束源：

- 脚本扩展名白名单：`.py / .sh / .js / .mjs`（只收文本脚本，不收二进制/可执行位）；
- 单文件 ≤ 256KB（与 `resource_service` 上限同源），内容不允许 NUL；
- 路径必须是 `skills/<name>[/<sub>]/<file>`：
  - 拒绝绝对路径、`~`、反斜杠、盘符、NUL、`..`/空片段（`ARTIFACT_PATH_*`）；
  - 技能名 `[a-z0-9][a-z0-9._-]*`，层级 ≤ 6 段；
- 每个 profile 的技能文件数上限 64（`ARTIFACT_TOO_MANY_SKILL_FILES`）。

`console/services/resource_service.py`：

- `normalize_artifact_path`：`SKILL` 由「只允许 .md」扩展为「.md 文档 + 白名单脚本」，
  非白名单扩展名仍是 `ARTIFACT_EXTENSION`；
- `create_artifact`：技能脚本走内容约束（`ARTIFACT_CONTENT_INVALID`）+ 条数上限。

> 核查结论：profile artifacts **原本不支持脚本文件**（`kind=SKILL` 只收 `.md`，
> `kind=OTHER` 虽能存但不会进 `body.profile`），所以按任务要求做了扩展。

### 2.2 技能制品：发布期内联（新字段 `profile.skill_files`）

`console/services/profile_inline_service.py`：

- `effective_published_skill_files()`：`(path)` 维度上取已发布、路径属于
  `skills/<name>/…`（非 `SKILL.md`）、扩展名白名单内的制品；
- `_inline_skill_files()`：逐条校验路径/内容/大小 → 计算 sha256 → 与库内 `sha256`
  逐字核验（不符 → `PROFILE_SKILL_FILE_SHA_MISMATCH`）→ 写进
  `body.profile.skill_files = [{path, version, sha256, body}]`；
- `documents` 保持「只含 SOUL/AGENTS/skills/*/SKILL.md」，脚本**不进 system_prompt**。

`shared/protocols/config_schema.py`：`_PROFILE_SCHEMA` 新增 `skill_files`
（`maxItems=64`，path/version/sha256/body），Runtime 配置校验与 Console 发布校验同源。

### 2.3 技能文件落盘（Runtime 配置收敛时）

`runtime/skill_workspace.py`（新）：

- 输入：生效配置里的 `body.profile.skill_files`；目标：`<workspace>/skills/<name>/…`；
- **sha256 核验**：声明 sha 与逐字内容不符 → 不写盘，记 `SKILL_FILE_SHA_MISMATCH`；
- **路径防穿越**：逐段校验 + 符号链接检查 + realpath 包含检查（`SKILL_PATH_ESCAPE`）；
- **原子写**：`tmp + os.replace`；文件权限 0644（脚本通过解释器执行，不需要可执行位）；
- **版本切换清理**：只删除 `skills/.fa_manifest.json` 记录过、本版不再出现的文件
  （不碰用户/其他系统文件），随后清理空目录 —— 旧版本脚本不会被模型误用；
- 错误逐条记录在 `SkillSyncResult.errors`，**不阻断配置收敛**；结果通过
  `RuntimeStateStore.last_skill_sync()` 可诊断。

`runtime/config_store.py`：`_refresh_channel_system_prompt()` 是同一条「配置收敛」路径
（`__init__` 启动、`apply_config`、`confirm_healthy`、`mark_unhealthy`、
`rollback_to_last_good` 都调用它），因此落盘与回滚天然同步：配置回滚 → 技能文件随旧
版本 body 重新物化并清理新版本文件。

### 2.4 system_prompt 技能目录提示

`shared/protocols/profile_prompt.py`：

- 新增 `skill_names()` / `skill_workspace_hint()`；
- `build_system_prompt(..., skill_root=<workspace>/skills)` 在技能段后追加一段
  「技能文件已落盘到工作区：report（/workspace/skills/report/）……请用 local_exec 运行，
  workdir 传该技能目录，命令里用相对路径；local_exec 每次执行都要人工审批。」
- 该提示**只在 Runtime 侧**注入（Console 发布校验不传 `skill_root`），发布字符数口径
  不变（脚本本来也不进 prompt）。

### 2.5 本地执行工具 `local_exec`（privileged）

`runtime/local_exec.py`（新）+ `runtime/local_tools.py` / `runtime/service.py` 接线：

| 约束 | 实现 |
|---|---|
| Schema | 内置工具，参数 `command`（必填）/`workdir`/`timeout`，描述里写明「容器内执行、每次人工审批」 |
| cwd 限工作区 | `workdir` 必须是工作区内相对路径；realpath 包含检查；绝对路径/`..`/反斜杠/盘符/符号链接一律拒绝（`LOCAL_EXEC_WORKDIR_INVALID`/`LOCAL_EXEC_WORKDIR_ESCAPE`） |
| 超时强杀 | 默认 20s，上限 120s；`start_new_session=True` + 超时 `os.killpg(SIGKILL)`，子进程不会继续写文件 |
| 输出上限 | 每条流 64KB，超出截断并标记 `stdout_truncated`/`stderr_truncated` |
| 环境变量 | 只透传 PATH/LANG/TZ 等白名单；`HOME=workdir`、`FA_WORKSPACE=<workspace>`；Provider 密钥等 `FA_*` 一律不传 |
| 风险级 | `privileged`：执行前挂起审批；**每次调用都要人批准** |
| 效果账本 | `read_only=False` → 进 `GuardedToolExecutor`，同一 `call_id` 不重复执行 |
| 开关 | `tools.local_exec`（缺省启用，`false` → 不下发且执行端拒绝 `LOCAL_EXEC_DISABLED`） |

`runtime/service.py`：

- 按 **app 自己**的 `runtime_store`（配置/工作区）构造 `local_exec`，不写全局注册表 ——
  同进程多个 app/夹具不会互相覆盖工作区；
- `_prepare` 的内置工具列表与 `_channel_runner` 的工具目录都带上它（同一份
  `tools.allowed/denied` + `max_visible_tools` 筛选，与 MCP 工具同源）；
- 未授权写工具不下发：通道未开写（`write_enabled=False`）时 `local_exec` 既不进 Schema
  也不执行（fail-closed）。

`runtime/approvals.py`（复用通道工具链批 t_61a05d3c 的风险级闸门）：

- `ToolApprovalPolicy` 新增 `approved_calls` / `dry_run` / `privileged_always`；
- **privileged 不因「通道关闭写审批」而直通**：只有「人工批准后的重放」
  （`approved_tool_calls` 非空）与 DryRun（写工具被 mock）例外 —— 否则管理员把
  `write_approval_required=false` 一关，`local_exec` 就变成免审批执行，违背需求 §2.4。

`runtime/effects.py`：

- `NO_EFFECT_ERROR_CODES` 增加 `LOCAL_EXEC_DISABLED / _WORKDIR_INVALID /
  _WORKDIR_ESCAPE / _ARGUMENT_INVALID / _COMMAND_INVALID / _UNAVAILABLE`
  （这些错误命令根本没启动，可以安全重试）；
- **不含** `LOCAL_EXEC_TIMEOUT`：命令已启动并被 SIGKILL，可能已有部分副作用 →
  按「结果未知」处理，绝不自动重试；
- 「结果未知」回执补上错误码（`写操作未确认成功（<code>，可能已生效）…`），
  便于用户/对账定位。

`mocks/mock_llm.py`：新增 `tool_arguments` 参数覆盖（效果级用例要精确指定
`command/workdir/timeout`），并为 `local_exec` 提供默认无副作用参数。

---

## 3. 效果级测试（`tests/test_local_exec_skill_workspace.py`，17 条）

真实进程内 uvicorn（mock-llm / mock-wecom）+ 真实 `create_app`，断言口径是**副作用**
而不是接口状态码：

| 用例 | 断言口径 |
|---|---|
| `test_skill_script_upload_accepts_whitelisted_script` | `kind=SKILL` + `skills/report/scripts/run.py` → 201，`sha256` 与内容一致 |
| `test_skill_script_upload_rejects_bad_paths`（5 组） | `.txt/.exe` → `ARTIFACT_EXTENSION`；`../`、`//`、绝对路径 → `ARTIFACT_PATH_*` |
| `test_skill_script_upload_rejects_nul_and_oversize` | NUL → `ARTIFACT_CONTENT_INVALID`；256KB+ → 413/400 |
| `test_publish_inlines_skill_scripts` | 发布版本 `body.profile.documents` 只含 SKILL.md；`skill_files` 含脚本 path/version/sha256/body |
| `test_apply_config_materializes_skill_scripts` | 工作区真的出现 `skills/report/scripts/run.py`，内容与 **sha256 一致**；manifest 记录；system_prompt 含技能目录提示 |
| `test_version_switch_removes_stale_skill_files` | 版本切换后旧脚本被删除、新内容生效、`last_skill_sync()["removed"]` 如实 |
| `test_skill_script_runs_only_after_approval` | 审批前脚本**未执行**（无 output.txt）→ 批准后脚本真实执行、output.txt 写入 `done`、`REPORT_READY:report` 出现在回填给模型的 tool 消息里、回复含工具结论 |
| `test_reject_does_not_execute_local_command` | 拒绝 → 无任何文件产生 |
| `test_workdir_traversal_is_rejected` | `workdir=skills/../../` → 工具结果含 `WORKDIR`，工作区外没有文件 |
| `test_timeout_kills_process_group` | `sleep 5` + `timeout=1`：批准后 < 4.5s 返回，1s 后超时命令的 `late.txt` 仍不存在（进程组被强杀），tool 消息含 `LOCAL_EXEC_TIMEOUT` |
| `test_disabled_switch_hides_and_blocks_local_exec` | `tools.local_exec=false`：模型 Schema 无 `local_exec`、无审批项、无执行 |
| `test_executor_rejects_absolute_workdir_and_caps_output` | 绝对 workdir → `LOCAL_EXEC_WORKDIR_INVALID`；200KB 输出被截断到 ≤64KB |
| `test_executor_disabled_switch_blocks_run` | 禁用时执行器直接拒绝 `LOCAL_EXEC_DISABLED` |

运行：

```bash
cd backend/flash-agent-backend
.venv/bin/python -m pytest -o addopts="" -q tests/test_local_exec_skill_workspace.py
# 17 passed
```

回归（同批相关套件）：`test_audit_tool_chain_approval`（13 passed）、
`test_profile_injection`/`test_resources_api`/`test_mocks`（48 passed）、
`test_fr012_no_duplicate_write`、`test_fr013_dry_run_compare` 均通过。

**全量 pytest**（隔离 worktree，`PYTHONPATH=<worktree>` + 主仓 venv）：

```
$ .venv/bin/python -m pytest -o addopts="" -q
2 failed, 865 passed, 1 skipped in 645s
```

两条失败均为**并行卡/环境原因**，与本卡改动无关（证据见
`docs/evidence/local_exec_skill_workspace/full_pytest.log`）：

| 失败 | 归因 |
|---|---|
| `tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec` | 项目级 `docs/contracts/openapi.json` 已含并行卡的 `/api/v1/confirmations` 三条路由，本仓库 app 尚未合入该路由。本卡用 `scripts/export_openapi.py` 导出到临时文件对比：`profiles` / `profile-artifacts` 片段**逐字一致**，本卡不需要重导契约 |
| `tests/test_bug_r3_001_provider_failure.py::test_end_to_end_provider_500_approval_failed_then_retry` | 失败尝试被 AUD-007 的审批回执 journaling 写进会话（`record_approval_outcome` 对 `failed` 也落盘），与 MINOR-01「失败不落 user 轮」冲突。**在审查分支 worktree（commit `ae0c2d6`，未含本卡改动）上同样失败**，属该并行卡的收敛项 |

本卡为验证「无工具场景关键词兜底」仍可用，在该用例的配置里显式
`tools.local_exec=false`（还原「一个工具都没有」的原始场景），
`test_fr013_dry_run_compare` 的 `task.tool_specs` 由 1 改成 2（工具面新增内置
`local_exec`，两个引擎相同、比较仍同口径，dry_run 下写工具被 mock）。

---

## 4. 契约影响

- **Runtime 配置 Schema**（`shared/protocols/config_schema.py`）新增可选字段：
  - `body.profile.skill_files`（数组，≤64）；
  - `tools.local_exec`（boolean，缺省启用）。
  两者均为**可选**，旧配置不受影响；`/v1/execute` 请求/响应结构未变。
- **Console OpenAPI**：本卡只改了上传/发布的**校验逻辑**，没有新增/修改路由与请求响应
  Schema。用 `scripts/export_openapi.py` 导出到临时文件对比确认：
  `profiles` / `profile-artifacts` 相关路径片段与现有契约**逐字一致**，无需重导。
  （当前 `docs/contracts/openapi.json` 与 main 的差异来自并行卡的
  `/api/v1/confirmations` 路由，与本卡无关。）

---

## 5. 边界与已知限制

1. **隔离层就是容器**：`local_exec` 不做 namespace/chroot 沙箱。安全前提是 Runtime
   容器按部署文档运行（非 root、`cap_drop: ALL`、`no-new-privileges`、不挂
   `docker.sock`、不挂宿主根目录），见 `docs/deployment/05_runtime.md` §5.1。
   需要更强隔离（只读根、独立网络、cgroup 限额）属部署加固项。
2. **命令是 shell 语义**（`bash -lc`）：这是「跑技能脚本」的必要能力，靠人工审批 +
   容器隔离兜底，不做命令白名单（白名单会挡住真实技能）。
3. **审批是阻塞式**：`local_exec` 每次调用都挂起，只有批准后的重放才执行；管理员关掉
   通道写审批也不会绕过（这是刻意设计）。
4. **旧版本清理只删自己写过的文件**：依赖 `skills/.fa_manifest.json`；用户手工放进
   `skills/` 的文件不会被删。
5. **前端**：Console 的技能脚本上传 UI 尚未展示 `.py/.sh/.js`（后端已支持），
   前端配套可按需另行派卡。

---

## 6. 与 main 的关系（并行卡状态，交接必读）

本卡分支基于 `main@1e4f48d`（全量 865 passed 的证据就是在这个基线上跑出来的）。

写作时 `main` 已推进到 `8e522e0`（RT-001/SEC-005 卡），但该提交**无法单独 import**：
`console/api/routes/fleet.py` 导入 `RuntimeFilterOptionsOut`，而 `console/api/schemas.py`
的定义还没有提交（在共享工作区里是未提交修改）——即 main 的 HEAD 处于并行卡的中间态。
本卡尝试 rebase 到 `8e522e0` 后，Console 夹具全部因该 `ImportError` 失败，因此**回退到
`1e4f48d` 基线**，保证分支自洽、证据与代码一致。

合入时请先让 RT-001/SEC-005 卡把 `console/api/schemas.py` 的改动提交上去，再对本分支
做 rebase/merge；本卡改动与 RT-001 的启动 Schema 校验无冲突（`skill_files`、
`tools.local_exec` 都是 Schema 内的可选字段）。
