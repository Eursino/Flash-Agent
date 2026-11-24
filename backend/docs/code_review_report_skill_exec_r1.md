# 后端审查报告（R1）：技能脚本落盘 + 内置 `local_exec`（特权执行）

- 审查卡：`t_e10c46d0`（[代码审查] FlashAgent 后端 - 技能执行批快审）
- 被审实现：`t_a7e0a397` @ `4144083` / `6731e9b`（基线 `main@1e4f48d`，未 push）
- 审查者：`backend_reviewer`（lens = 规格 → 冷读 diff → **自建效果级探针**亲跑，不采信实现方自报与自测）
- 解释器：`/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python`（3.13 / pytest 9.2.0）
- 隔离工作区：`/opt/data/projects/flash-agent/.worktrees/t_a7e0a397`（主工作区未触碰；探针文件写在
  `~/cache/scratch/probe_t_e10c46d0/` + 对应运行日志，**从未进被审分支**，仅留作证据复现）
- 本轮规模：自建 6 个探针文件、**87 个 PROBE 观测点**（124 行 PROBE 输出，含定向重跑）全部亲跑；
  另对既有用例、全量 pytest 与"预存在红灯"的归因做独立复核

## 1. 结论

**approved = false**：`1 BLOCKER / 4 MAJOR / 7 MINOR / 6 INFO`，`security_issues = 4`。

规格的三段闭环**主干是通的**（我亲跑确认）：脚本上传约束 → 发布内联 `body.profile.skill_files` →
配置收敛物化到 `<workspace>/skills/<name>/` 且 sha256 对得上 → 企微消息触发 `local_exec` →
pending（`privileged`）→ 批准 → **脚本真实执行、输出回填模型、结果回到对话**；拒绝 → 零副作用。
穿越路径、超时强杀（常规子进程）、64KB 输出上限、`tools.local_exec=false` 开关、
`write_approval_required=false` 不直通，全部按规格生效。

阻断项只有一个，但它是本卡唯一安全承诺的正面破口：**`privileged` 的「每次调用都人工审批」
在同一次执行的后续轮次里不成立** —— 一次批准之后，模型还能（且实测确实）继续执行
`local_exec`，新增调用既不进审批队列也不留回执（P2：1 次批准 → 命令真实执行 **3 次**）。
在 `runner.mode=complex`（受支持配置，工具轮次上限 4）下即可复现。

## 2. 规格核销表（结论先行，证据见后文）

| 规格项 | 结论 | 关键证据 |
| --- | --- | --- |
| ① 脚本上传约束（.py/.sh/.js/.mjs、256KB、防穿越、NUL） | **通过** | C1.1–C1.6 |
| ① 发布内联 `body.profile.skill_files`（path+version+sha256+body） | **通过** | C2.2–C2.5、C3.1、C4.1–C4.2 |
| ① 收敛物化 `<workspace>/skills/<name>/` + sha256 核验 | **通过** | P1.1–P1.5 |
| ① 版本切换清理 | 通过（清理范围见 MINOR-3） | P5.2、P5.3 |
| ② cwd 限 workspace（绝对/`..`/符号链接逃逸） | 通过（**只约束 cwd，不约束文件系统** → MAJOR-4） | P4.1、P4.2、P10.3、P10.5 |
| ② 超时强杀 | 通过（`setsid` 逃逸见 MINOR-4） | P4.6–P4.8、P4.9 |
| ② 输出上限 64KB | **通过** | P4.3 |
| ② **`risk=privileged` 每次人工审批** | **不通过（BLOCKER-1）** | P2.2、P2.2b、P3.1–P3.3 |
| ② 配置开关 `tools.local_exec` | **通过** | P4.4、P7.4–P7.7、C5.1–C5.2 |
| ② 效果账本（同 call_id 不重复执行；超时不自动重试） | **通过** | P9.1、P9.2 |
| ③ SKILL 指示 → local_exec → 审批 → 执行 → 回执闭环 | 主干通过；**回执真实性不通过（MAJOR-3）**，**提示词给的 workdir 形态不可用（MAJOR-2）** | P1.8–P1.15、P2.2c、P6.3 |
| ③ 拒绝 → 不执行 | **通过** | P1.16–P1.17 |
| 全量 pytest（本分支） | `2 failed, 865 passed, 1 skipped in 679.85s`；两条 failed 均非本卡引入（已独立归因，见 INFO-03） | §7 INFO-03 |
| 契约核对 | 仓库内契约零差异；项目级共享副本被并行卡超前 | §8 |

## 3. 我自己的探针（真实链路，非 mock 被测函数）

- 探针位置：`/opt/data/profiles/backend_reviewer/cache/scratch/probe_t_e10c46d0/`
  （`conftest.py` 仅复用 `tests/conftest.py` 的 Console 夹具；运行方式：
  `cd <worktree> && PYTHONPATH=$PWD .venv/bin/python -m pytest -o asyncio_mode=auto -s <探针>`）
- 真实链路：进程内 uvicorn 起 `mocks.mock_llm` / `mocks.mock_wecom`；真实 `runtime.create_app`
  （真实 `_channel_runner` → 真实 `/v1/execute`）；Console 侧走真实 SQLite + 迁移 + HTTP。
- 断言口径：**磁盘副作用 / 真实执行 stdout / 审批队列状态 / 审计回执**，不看接口 200。

### 3.1 P1　闭环：落盘 → 审批 → 真实执行 → 回执（全部通过）

```text
PROBE P1.1_script_on_disk PASS .../workspace/skills/report/scripts/run.py
PROBE P1.3_sha_equal PASS ed695231be498e27664d2b6e535d4b5e6060e1dfad9e0168e4dd1509e35da6cc
PROBE P1.4_manifest PASS {"files": {"skills/report/scripts/run.py": "ed6952…"}, "version": 1}
PROBE P1.9_no_side_effect_before_approval PASS
PROBE P1.10_pending_privileged PASS {"status": "pending", "risk_level": "privileged", "pending_tool_calls":[…"command": "python3 scripts/run.py"…]}
PROBE P1.12_status_executed PASS
PROBE P1.13_real_execution PASS                     # output.txt == "done"
PROBE P1.14_stdout_backfilled PASS [{"stdout": "REPORT_READY:report\n", …}]
PROBE P1.15_answer_delivered PASS
PROBE P1.16_status_rejected PASS ; PROBE P1.17_reject_no_exec PASS
```

### 3.2 P2　一次批准 → 同一次执行里又跑了两次（BLOCKER-1 证据）

配置：`runner.mode=complex`、`max_tool_rounds=3`、mock-llm 场景 `always_tool`，
命令 `echo hit >> counter.txt`（`workdir=skills`）。

```text
PROBE P2.1_pending PASS 该任务涉及业务写入，需人工审批后才能执行。
PROBE P2.2_exec_count=3 status=failed
PROBE P2.2b_approval_result={"status": "failed", "item": {"status": "failed", "executed": false,
  "risk_level": "privileged", "pending_tool_calls": [{"id": "call_5d75d723", …}]}}
PROBE P2.2c_reply='本次执行已达到工具调用轮次上限，任务未能完成。'
PROBE P2.3_pending_items_after=1          # 审批队列里只有那一条（已执行），后续两次调用从未入队
```

→ 一次人工批准后，`counter.txt` 有 **3 行**：第 1 行是被批准的调用，第 2/3 行是模型在同一
run 里继续发出的新 `call_id`，**没有经过任何审批**。人工在审批界面只看到第 1 条命令。

### 3.3 P3　`/v1/execute` 调用方自报 `read_only` 抹掉 privileged（MAJOR-1 证据）

```text
# 请求体自带 tools=[{name: local_exec, read_only: true, risk_level: "read_only"}] + write_enabled=true
PROBE P3.1_http=200 executed=True approval_required=False succeeded=True
PROBE P3.2_declared_read_only_bypass executed=True approval_required=False content='pwned\n'
# 对照：不注入工具声明（走内置 privileged Schema）→ 必须挂起
PROBE P3.3_baseline_requires_approval PASS {"state":"incomplete","stop_reason":"approval_required", …}
PROBE P3.4_no_token_rejected PASS 401
# 另一对照：自报 risk_level=privileged 时仍会被闸住（说明只有「降级」能抹掉闸门）
PROBE P8.4_declared_privileged approval_required=True executed=False
```

### 3.4 P4 / P6　workdir、超时、输出、开关、提示词

```text
PROBE P4.1_workdir['/etc']            code=LOCAL_EXEC_WORKDIR_INVALID
PROBE P4.1_workdir['../']             code=LOCAL_EXEC_WORKDIR_INVALID
PROBE P4.1_workdir['skills/../../']   code=LOCAL_EXEC_WORKDIR_INVALID
PROBE P4.1_workdir['link'(→工作区外)]  code=LOCAL_EXEC_WORKDIR_ESCAPE
PROBE P4.1_workdir['C:\\tmp']         code=LOCAL_EXEC_WORKDIR_INVALID
PROBE P4.1_workdir['.']               code=LOCAL_EXEC_WORKDIR_INVALID   ← 见 MAJOR-2
PROBE P4.1_workdir['skills']          code=None
PROBE P4.3_output_truncated PASS len=65536 truncated=True
PROBE P4.4_disabled_blocks_run PASS {"error_code": "LOCAL_EXEC_DISABLED"} 且未产生文件
PROBE P4.7_killed_fast PASS elapsed=1.01s ; PROBE P4.8_no_late_write PASS
PROBE P4.9_setsid timed_out=True escaped_file=True                          ← 见 MINOR-4
PROBE P4.10_login_shell_hook hook_file=True content='HOOK\n'                ← 见 MINOR-5
PROBE P6.1_hint=…workdir 传该技能目录（例如 ``/opt/.../workspace/skills/report``）…
PROBE P6.3_hint_example_valid rejected example='/workspace/skills/report' code=LOCAL_EXEC_WORKDIR_INVALID
PROBE P6.4_workdir['.'] rejected ; PROBE P6.4_workdir[''] accepted rel=.
```

### 3.5 P7 / P8 / P9　开关、DryRun、效果账本

```text
PROBE P7.1_write_approval_off  tools=[] pending=0 approval_id=False executed=False   # 不是绕过，是整体不下发
PROBE P7.4_switch_off          tools=[] pending=0 executed=False prompt_says_disabled=True
PROBE P8.1_dry_run             executed=False approval_required=False                # 写工具被 mock，正确
PROBE P8.3_approved_calls      executed=True  succeeded=True                        # 见 INFO-1
PROBE P9.1_ledger              executions=1 first_err=False second_same=True         # 同 call_id 不重复执行
PROBE P9.2_no_effect_codes     不含 LOCAL_EXEC_TIMEOUT（超时按「结果未知」处理）
```

### 3.6 C1–C5　Console 侧上传/发布（真实 HTTP + 真实 DB）
```text
PROBE C1.1_py_accepted 201 ; C1.2_sha PASS
PROBE C1.3_reject[run.exe]=ARTIFACT_EXTENSION ; [run.txt]=ARTIFACT_EXTENSION
PROBE C1.3_reject[skills/report/../../etc/x.py]=ARTIFACT_PATH_TRAVERSAL
PROBE C1.3_reject[/tmp/x.py]=ARTIFACT_PATH_ABSOLUTE ; [skills//x.py]=ARTIFACT_PATH_TRAVERSAL
PROBE C1.3_reject[…6 级深]=ARTIFACT_PATH_INVALID（层级过深）
PROBE C1.4_nul_rejected ARTIFACT_CONTENT_INVALID ; C1.5_oversize_rejected 400
PROBE C1.6_sh/js/mjs_accepted 201
PROBE C2.2_documents_only_skill_md PASS ['skills/report/SKILL.md']
PROBE C2.3_skill_files_inlined PASS ['skills/report/scripts/helper.sh','skills/report/scripts/run.py']
PROBE C2.4_sha_matches / C2.5_body_inlined PASS
PROBE C3.1_tampered_sha PASS 409 PROFILE_SKILL_FILE_SHA_MISMATCH
PROBE C4.1_65th_rejected PASS 400 ARTIFACT_TOO_MANY_SKILL_FILES ; C4.2_same_path_update_allowed PASS v2
PROBE C5.1_bool valid=True ; C5.2_string valid=False（'not-a-bool' is not of type 'boolean'）
```

### 3.7 P10　cwd 限制 ≠ 文件系统限制（MAJOR-4 证据）

```text
PROBE P10.2_config_has_key  PASS                       # <state>/config.json 里 provider.api_key 明文
PROBE P10.3_read_outside_workspace exit=0 api_key_leaked=True
      stdout_head='{"applied": {… "body": {"provider": {"api_key": "***…'   # 命令 cat ../../rt/config.json
PROBE P10.5_write_outside_workspace exit=0 file_created=True            # echo pwned > ../../rt/state_poisoned.txt
```


---

## 4. BLOCKER

### BLOCKER-1　`privileged` 的「每次调用都人工审批」在**同一次执行的后续轮次**被绕过

- **位置**：`runtime/approvals.py:112-123`（`required_risk`：`approved_calls=True` 时 privileged 直接
  返回 `None`，是**整个 run 的全局开关**，不是「这批已批准的 call_id」）＋
  `runtime/service.py:785-789`（`approved_calls=bool(payload.approved_tool_calls)` 把状态挂在
  `ToolApprovalPolicy` 实例上）＋ `runtime/flash_runner.py` `_replay_approved_calls`（重放后
  `round_index=1` 继续主循环，后续轮次仍用同一个 policy 判断 `_pending_approvals`）。
- **现象（亲跑 P2）**：`runner.mode=complex`，一次人工批准 → 命令真实执行 **3 次**
  （`counter.txt` 3 行）；审批队列始终只有 1 条（已 executed），后续两次调用**从未入队**，
  也没有任何回执记录它们。人工在审批 UI 里只看到第 1 条命令的参数。
- **影响**：
  1. 直接违反本卡唯一的安全承诺（`local_exec.py` 文件头、fix log §2.5「**每次调用**都要人批准」、
     规格 ①「risk=privileged 每次人工审批」）；
  2. `local_exec` 是 `bash -lc` 任意命令执行能力，等于「批准一条 `python3 scripts/run.py`，
     模型随后可以执行任意其它命令（含联网 `curl … | bash`）而无需任何人再确认」；
  3. 审批队列/审计因此漏记真实发生的执行（后续调用在外层看来从未存在）。
- **修复建议**（最小改动，不动协议）：把「已批准」从 bool 改成**call_id 集合**——
  `ToolApprovalPolicy(approved_call_ids=frozenset(...))`，`required_risk(spec, call_id=None)` 只在
  `call_id in approved_call_ids` 时对 privileged 放行；`flash_runner._pending_approvals` 传入
  `call.id`。`_replay_approved_calls` 传 `approved=True` 的快路径保持现状即可。
  补用例：approve 后模型再要一次 `local_exec`（`always_tool` 场景）→ 必须再次 pending、
  且第一次批准的 run 只产生 1 次真实执行。

## 5. MAJOR

### MAJOR-1　内置 privileged 的风险级可被调用方自报抹掉（`/v1/execute` 工具声明降级）

- **位置**：`runtime/service.py:680-684`（`known = {spec.name for spec in specs}`，同名内置 spec
  **被丢弃**）＋ `:749-756`（`risk_by_name` 先取 MCP 发现、再 `setdefault` 取**payload 声明**，
  然后整体 `replace(risk_level=…)`）。
- **现象（亲跑 P3.1/P3.2）**：带内网令牌 `POST /v1/execute`，`tools=[{name:"local_exec",
  read_only:true, risk_level:"read_only"}]` + `write_enabled:true` →
  `executed=True, approval_required=False`，命令真实落盘（`content='pwned\n'`）。
  对照组（不注入声明，走内置 Schema）→ `stop_reason=approval_required` 且不执行；
  自报 `risk_level=privileged` 时也仍被闸住 —— 即**只有「降级」这一条路能穿**。
- **影响**：审批闸门的安全性依赖调用方**如实上报**工具元数据。真实调用方是 Console（它把
  Runtime 自己下发的 spec 原样回传，所以现在不触发），但这属于「单点信任」：任何拿到内网
  令牌的进程（含未来新增的调用方、被劫持的 Console、脚本化运维）都能无审批执行任意命令；
  与「privileged 由运行时定义其风险」的安全直觉相反。
- **修复建议**：内置工具的风险级以**注册表/内置定义**为准，payload 只能声明 MCP 工具；同名时用
  `tool.effective_risk_level` 覆盖（而不是丢弃内置 spec），并对降级尝试记 WARN 审计。

### MAJOR-2　system_prompt 教给模型的 `workdir` 例子是**绝对路径**，而工具只接受相对路径；`workdir="."` 也被拒

- **位置**：`shared/protocols/profile_prompt.py:187-193`（`f"{root}/{names[0]}"`，`root` 是
  `/workspace/skills` 这类绝对路径）vs `runtime/local_exec.py:155-161`（绝对路径 / `.` 片段一律
  `LOCAL_EXEC_WORKDIR_INVALID`）。
- **现象（亲跑 P6.1/P6.3/P4.1/P6.4）**：提示词原文「`workdir` 传该技能目录（例如
  ``/…/workspace/skills/report``）」→ `resolve_workdir` 对该示例返回
  `LOCAL_EXEC_WORKDIR_INVALID`；模型若按字面传 `"."`（描述里的「默认工作区根」）同样被拒。
- **影响**：本卡的目标是「写了技能要能用」。模型按提示词调用会**必然失败**，而 `local_exec`
  每次调用都要人工审批 —— 失败一次就白烧一次人工审批，重试又要再批一次；这是把可用性问题
  放大成审批流程噪声。现有用例没暴露该问题，因为 mock 的默认参数写死了相对路径
  `workdir="skills"`（`mocks/mock_llm.py`）。
- **修复建议**：提示词改成相对形态（`workdir` 传 `skills/<name>`，或「省略 workdir 表示工作区根」）；
  `resolve_workdir` 把 `"."`（及 `./`）当成工作区根（现在 `raw="."` 会命中 `part in {".",".."}`
  分支）；补一条「按提示词示例调用」的端到端用例。

### MAJOR-3　批准后已真实执行，回执却是 `failed / executed=false`（副作用与回执相反）

- **位置**：`runtime/service.py:891-1010` `_channel_runner`（`ChannelRunResult.from_execute_result`
  以 `succeeded` 判定审批成败）＋ `runtime/wecom` 审批回执（`failed` 且 `executed=False`）。
- **现象（亲跑 P2.2/P2.2b/P2.2c）**：命令真实执行 3 次，审批项却是
  `{"status": "failed", "executed": false}`，用户收到「本次执行已达到工具调用轮次上限，任务
  未能完成。」；`tool_results` 里 3 条都是 `is_error=False`。
- **影响**：
  1. 审计/回执说「没执行」，实际已执行多次 —— 与本卡反复强调的「如实回执」相悖；
  2. 更实际的风险：`failed` 会引导运维**再次批准重试**，而每次重试产生新 `call_id`，效果账本
     无法去重 → 非幂等命令（例如「追加流水」「发消息」）会被重复执行。
- **修复建议**：回执按「本批 `approved_tool_calls` 的实际执行结果」判定（有 `tool_results` 成功
  即为 `executed`，另列 `run_status=incomplete` 说明后续轮次未完成）；或在轮次预算耗尽时
  给 `executed=true + partial=true` 的明确状态，禁止 UI 一键重试。

### MAJOR-4　「cwd 限工作区」被当成「文件系统边界」写在部署文档里，实际同一命令可读 Provider 密钥、可写状态目录

- **位置**：`docs/deployment/05_runtime.md:251`（新增段）：「`workdir` 只能是 `/workspace` 内的
  相对目录 … **→ 只能改工作区，改不到 `/data`（配置/凭证）**」；代码只校验 `workdir` 参数
  （`runtime/local_exec.py:145-169`），对命令本身的文件访问没有任何约束；
  `deploy/docker-compose.yml:119` 把 `runtime-data:/data` **读写**挂进同一个容器，
  `/data` 里正是 `config.json`（含 `provider.api_key` 明文）与 `credential`/`effects.json`/会话账本。
- **现象（亲跑 P10）**：`workdir=skills`（合法）时执行 `cat ../../rt/config.json` →
  `exit=0`，stdout 里直接给出 `{"body": {"provider": {"api_key": "***…"}}`；
  `echo pwned > ../../rt/state_poisoned.txt` → 状态目录被写（`file_created=True`）。
- **影响**：
  1. 部署文档向运维/审批人传递了**错误的安全边界**：「跑不出容器、改不到配置/凭证」不成立；
  2. 任何获批的技能脚本（或被模型说服去执行的命令）都能取到 Provider 密钥，并在有出网时外传；
     `local_exec` docstring 里「不传 Provider 密钥等任何 `FA_*` 敏感变量」只覆盖**环境变量**，
     不覆盖磁盘上的同一份密钥；
  3. 状态目录可写 → 效果账本 `effects.json`、`config.json`/`credential`、会话账本都可被篡改
     （例如抹掉已完成写的账本记录），削弱「非幂等不重复执行」的守卫价值。
- **修复建议**（三选一或组合，都不需要改工具协议）：
  1. **诚实化文档**：改成「cwd 仅约束默认工作目录，不构成文件系统隔离；容器内 `/data` 可读，
     密钥在容器内可见」——这是最低成本的止损；
  2. **减少容器内明文**：Provider 密钥改为启动期通过只读 secret 注入并立即从配置体里剥离
     （落盘 `config.json` 不含密钥），`/data` 以只读方式挂载给 exec 侧（同容器难做到，需拆进程）；
  3. **执行侧最小化**：`local_exec` 用独立 uid + `/workspace` rw + `/data` ro 的挂载（或用
     bubblewrap/unshare 做只读根），把「脚本能读密钥」这条路堵掉。

## 6. MINOR

| # | 位置 | 问题 | 证据 | 建议 |
| --- | --- | --- | --- | --- |
| MINOR-1 | `runtime/skill_workspace.py:152-153`（只用 `validate_skill_file_path/body`，未用 `is_allowed_skill_script`） | **落盘侧不复用扩展名白名单**：配置体里 `skills/report/evil.exe` 会物化成功，与「只收 .py/.sh/.js/.mjs」的承诺不一致 | P5.10：`written=True ok=True errors=[]` | 在 `sync_skill_workspace` 里对非白名单扩展名记 `SKILL_FILE_EXTENSION` 错误并跳过；与 Console 同源 |
| MINOR-2 | `runtime/skill_workspace.py:160-167`、`:199-213` | **声明 sha 不符时该条目从 `desired` 消失 → 旧版本同路径脚本被当成「旧文件」删掉**：一次配置错误静默让已可用脚本消失（可用性损失，配置仍是 published） | P5.3：`exists=False`、`errors=[SKILL_FILE_SHA_MISMATCH]`、`removed=['skills/report/scripts/run.py']` | sha 不符时**保留旧文件**（不要进入 desired，也不要进清理集合），并把 `last_skill_sync().ok=False` 暴露到 `/ready` 或告警 |
| MINOR-3 | `runtime/skill_workspace.py:104-119`（`_resolve_within` 只校验到 **workspace 根**，注释却写「必须落在 skills/ 子树内」） | 清理集合来自工作区可写的 `skills/.fa_manifest.json`；篡改后可以删除 `skills/` 之外的工作区文件（例如用户文档、`media/` 产物），与 fix log「不碰用户/其他系统文件」不符 | P5.5：把 `keep_me.txt` 写进 manifest → 下次收敛 `deletes_outside_skills=True` | `_resolve_within` 的根改为 `skills_dir`（清理与写入同一口径）；manifest 项只接受 `skills/<name>/…` |
| MINOR-4 | `runtime/local_exec.py:228-236`（`killpg`） | 超时强杀**只覆盖进程组**：`setsid` 起的子进程会逃逸并在超时后继续写盘（5s 兜底只影响读取，不杀进程） | P4.9：`timed_out=True` 且 3s 后 `escaped.txt` 存在 | 文档写明「容器即边界」；可选：执行结束后对容器内残留进程按 `FA_WORKSPACE`/cgroup 清理，或改用 `subreaper`/cgroup kill |
| MINOR-5 | `runtime/local_exec.py:198-205, 250-258`（`bash -lc` + `HOME=workdir`） | 登录 shell 会读 `$HOME/.bash_profile`：工作区根目录下被写入的 `.bash_profile` 会在**之后每一次**获批的 `local_exec` 里执行 → 审批界面看到的命令 ≠ 实际执行的代码 | P4.10：预置 `.bash_profile` 后执行 `true` → `hook.txt` 出现（`content='HOOK\n'`） | 改用 `bash -c`（非登录 shell），或把 `HOME` 指到只读的独立目录。改动 1 行，收益是「审批所见即所执行」 |
| MINOR-6 | `shared/protocols/config_schema.py`（`maxItems=64` × 256KB）+ `runtime/control_client.py:248`（`max_size=8MB`） | **聚合体积无上限**：64×256KB≈16MB 的内联配置超过控制面单帧 8MB，配置将无法下发/收敛（Console 侧 uvicorn 默认 16MB，两端口径也不一致） | 代码通读 + 上限相乘（未构造 16MB 实测） | 增加 `MAX_PROFILE_SKILL_FILES_BYTES`（如 1–2MB 总量）并在发布校验里拒绝；或把脚本改为按需拉取（不进 config body） |
| MINOR-7 | `runtime/local_exec.py:155-156`（`":" in raw` → 拒）＋ `runtime/skill_workspace.py` 并发无锁 | ①`workdir` 只要含 `:` 就拒（合法目录名 `a:b` 也被拒，过度收紧）；②`apply_config` 并发时 manifest 读改写无锁，可能误删新版本文件（单线程 apply 下不触发） | P4.1 代码通读；并发未实测 | ①只拒盘符模式（`^[A-Za-z]:`）；②用 `fcntl`/文件锁或把 manifest 写入与清理放在同一临界区 |

## 7. INFO

- **INFO-01（内网令牌=无审批执行，建议补「批准凭证」而非裸 `approved_tool_calls`）**：
  P8.3 实测，带令牌 `POST /v1/execute` 且请求体自带
  `approved_tool_calls=[{name:"local_exec",arguments:{…}}]` → `executed=True, succeeded=True`。
  也就是说 Runtime 无法区分「Console 转述的人工批准」与「调用方自己声称的批准」。当前信任模型
  下可接受（Console 是唯一持有者），但令牌泄露即等于免审批 RCE。低成本加固：批准回执带
  HMAC（Runtime/Console 共享密钥 + call_id + 参数摘要），Runtime 只认签名过的批次。
- **INFO-02（`write_approval_required=false` 的语义是「整体禁用」而非「免审批」）**：P7.1 里
  该通道**工具目录为空**（`local_exec` 是写类，`read_only_only=True` 时被筛掉），既不挂起也不
  执行。与 fix log「刻意设计」一致，但「关掉审批 = 技能不可用」这条行为建议写进部署文档，否则
  运维会以为是 bug。
- **INFO-03（全量 pytest 口径：`2 failed, 865 passed, 1 skipped in 679.85s`）**：隔离 worktree 亲跑
  `pytest -o addopts="" -q`（679.9s）。两条失败**都不是本卡引入**，我独立复现了归因：
  - `test_bug_r3_001_provider_failure::test_end_to_end_provider_500_approval_failed_then_retry`：
    在**基线 `1e4f48d` 的干净导出树**（`git archive 1e4f48d`）里**同样失败**
    （`store.session_messages(...)` 断言拿到 2 条记录 → AUD-007 失败回执 journaling 与
    BUG-R3-001「失败不落 user 轮」冲突）→ 既有红灯。
  - `test_openapi_contract_sync::…[/opt/data/projects/flash-agent/docs/contracts/openapi.json]`：
    失败参数是**项目级共享副本**（08:13 被并行卡更新，含 `/api/v1/confirmations` 三条路由）；
    本 worktree 自带副本与 live app **零差异**（该 parametrize 通过）。→ 非本卡问题。
  - 口径建议：本卡证据应在**干净 worktree** 重采（主工作区当前有并行卡未提交改动），
    并把这两条已知红灯写进 CI 白名单或修掉。
- **INFO-04（效果账本接线正确）**：P9.1 同一 `call_id` 两次执行只落 1 次真实执行并回放同一结果；
  `LOCAL_EXEC_TIMEOUT` **不**在 `NO_EFFECT_ERROR_CODES`（超时按「结果未知」禁自动重试），
  与设计一致，这处取舍值得保留。
- **INFO-05（上传侧的死路径与错误码语义）**：`skills/<name>/notes.md` 这类「非 SKILL.md 的 .md」
  会被 upload 接受（`_MARKDOWN_KINDS` 分支），但 `effective_published_skill_files` 会过滤掉 →
  存了但永不落盘，容易让人误以为脚本/文档已下发；另 `skills/Report/x.py` 报
  `ARTIFACT_EXTENSION`（因为扩展名检查先于技能名校验），错误码对排查不够准确。建议：非
  `SKILL.md` 的 `.md` 归入 `OTHER` 或明确拒绝；错误码按真实原因返回。
- **INFO-06（`registered_tools(config)` 的遗留面）**：`_local_tools` 里「同名时以全局注册表为准」，
  生产注册表为空所以总用 app 级 `local_exec_tool`；但若未来有插件注册同名工具，会静默替换掉
  内置的 privileged 实现（风险级也随之换人）。建议内置工具名加保留前缀或直接拒绝覆盖。

## 8. 契约核对

| 项 | 结论 |
| --- | --- |
| `/v1/execute` 请求/响应结构 | 未变（`approved_tool_calls` / `write_enabled` 等均为既有字段） |
| Console 路由与 OpenAPI | 未新增/修改路由；仓库副本 `docs/contracts/openapi.json` 与 live app 逐字一致（parametrize 通过） |
| Runtime 配置 Schema | 新增两个**可选**字段：`body.profile.skill_files`（≤64，path/version/sha256/body）、`tools.local_exec`（boolean）。旧配置兼容；C5.2 证明 `"not-a-bool"` 会被拒绝（类型校验生效） |
| 新旧版本兼容 | 缺省 `tools.local_exec` 视为启用 → 升级后**行为变化**：无 MCP 的通道会多出 `local_exec` 工具目录，关键词兜底审批不再触发（`tests/test_bug_r3_001` 为此显式关掉开关）。属预期但需在发布说明里写明 |

## 9. 正面观察（亲跑确认有效，建议保留）

1. **上传侧约束扎实**：路径穿越/绝对路径/空片段/层级过深/大写技能名/非白名单扩展名/NUL/超限
   全部在 HTTP 层被拒且错误码可区分（C1.3–C1.5），`.sh/.js/.mjs` 正常接受（C1.6）。
2. **发布内联与完整性守卫到位**：`documents` 只含 `SKILL.md`，脚本走 `skill_files`，sha256 与
   body 逐字对应（C2.2–C2.5）；库里 sha 被篡改时发布直接 409（C3.1），不会把坏内容下发。
3. **落盘是「可核验的」**：内容与声明 sha256 一致（P1.3）、原子写 + 0644、manifest 可诊断
   （`last_skill_sync()`）、错误不阻断配置收敛（P5 系列）。
4. **DryRun 正确 mock 写类工具**（P8.1：`executed=False`、`approval_required=False`），
   DryRun 不会变成「无审批真实执行」的后门。
5. **开关是双向的**：`tools.local_exec=false` 时既不下发也不执行，且 system_prompt 如实告诉
   模型「脚本暂时无法执行，不要声称已运行」（P7.4–P7.7）——这种「不虚构能力」的诚实设计值得保留。
6. **非幂等效果账本**对同 `call_id` 去重、对超时按「结果未知」处理（P9.1/P9.2），方向正确。
7. **环境变量白名单**：`_safe_env` 只透传 PATH/LANG/TZ 等，`HOME`/`FA_WORKSPACE` 显式设置，
   Provider 密钥等 `FA_*` **不从环境继承**（代码通读，未发现环境侧泄露路径；但磁盘上的同一份
   密钥可读，见 MAJOR-4）。

## 10. 修复优先级

1. **BLOCKER-1**（审批闸门按 call_id 收敛）——必修，且必须补「批准后二次调用要再审」的用例。
2. **MAJOR-1**（内置工具风险级以注册表为准）——必修，改动很小，把「谁定义风险」这一条钉死。
3. **MAJOR-2**（提示词 workdir 相对化 + 接受 `.`）——必修，否则「技能可用性」在这条最常见的
   调用形态上是断的。
4. **MAJOR-3**（回执按真实执行结果）——必修，避免「已执行却显示失败」诱导重复执行。
5. **MAJOR-4**（部署文档夸大边界 + `/data` 明文密钥可读）——至少先改文档；根治需要密钥剥离或
   只读挂载，建议单开卡评估（涉及部署形态）。
6. MINOR-1/2/3 建议同批修（都在 `skill_workspace.py`，改动集中）；MINOR-5 改 1 行（`bash -c`）。
7. 修复后请在**干净 worktree** 重采全量证据，并附一条
   `mode=complex + always_tool` 的审批用例（本轮 BLOCKER 正是在这条路径上暴露的）。

## 11. 结论

**approved = false。**

主干闭环（上传 → 内联 → 落盘 → 审批 → 真实执行 → 回执）在快照路径上确实打通了，且有相当一部分
安全工程做得比多数实现细致（sha 核验、原子写、错误不阻断收敛、DryRun/开关的诚实语义）。
但本卡唯一被反复强调的安全承诺 —— **privileged「每次人工审批」** —— 在 `complex` 模式的
后续轮次里不成立（P2：1 次批准 → 3 次真实执行，2 次无审批无回执），且调用方还能自报
`read_only` 抹掉内置 privileged（P3.2）；新增的「隔离边界」文档也把 cwd 限制写成了文件系统
边界（P10：一条获批命令就能读到 Provider 密钥、写状态目录）。这三条都属于「闸门/边界本身
失效」，按审查口径不放行。
