# v1.3.5 FIX-TOOLS-ALLOWED-DEFAULT 证据包（后端）

卡号 `t_9208f9bd`。分支 `v1.3.5/tools-allowed-default`（独立 worktree
`backend/flash-agent-backend/.worktrees/t_9208f9bd`，未 push、未动 main）。

- 基线：`33d0040`（v1.3.4，= `origin/main`）
- 修复提交：`cbb5c22`
- 证据提交：见本目录所在 commit

## 1. 根因与修复

`shared/protocols/config_schema.py::default_runtime_config()` 把 `tools.allowed`
写成 `[]`。M-02 的授权口径是**三态**
（`runtime/tool_runtime.py::resolve_authorized_tools`）：

| 取值 | 语义 | 后果 |
|---|---|---|
| 键缺失 / `null` | 不做工具级限制 | 启用的工具正常下发 |
| `[]` | 白名单空集 = **全部禁用** | 工具不进 Schema、不许执行 |
| `[names]` | 仅这些工具 | 其余全禁 |

于是「只启用 `tools.http_request.enabled` / `tools.local_exec`、不动 `allowed`」的配置
一出生就被全禁：通道/执行两面的目录都是空的 → 模型拿不到 tools → 只能把调用写成
DSML 文本 → `unresolved_tool_intent`（用户看到「工具没执行」，配置却没有报错）。

修复：默认配置**省略** `allowed` 键（= 不限制），`denied` 保持 `[]`（无禁止项）。
`schema/` 未改：`allowed` 仍是 `array`（省略键即合法），契约不变（见 §6）。

## 2. 证伪 before / after（同一份用例文件）

用例：`tests/test_v135_tools_allowed_default.py`（9 例）。同一文件拷到基线 commit 的
独立 worktree 跑，得到「measured」的 before 红 → after 绿：

| # | 用例 | `33d0040`（before） | `cbb5c22`（after） |
|---|---|---|---|
| t1 | 解析器三态（None / [] / [names]） | PASSED | PASSED |
| t2 | 默认配置＝不限制且仍合规 | **FAILED**（默认 `allowed=[]`） | PASSED |
| t2b | `allowed=[]` 仍合法（显式全禁可表达） | PASSED | PASSED |
| t3 | ToolSelector 三态 | PASSED | PASSED |
| t4 | 通道目录口径（默认/[]/[names]） | PASSED | PASSED |
| t5 | 存量 `allowed=[]` 合并后仍全禁 | PASSED | PASSED |
| t6 | `allowed=[]` + `http_request.enabled=true` → 0 下发 → DSML → unresolved | PASSED（这就是缺陷现场） | PASSED |
| t7 | 默认配置 + `enabled=true` → Schema 含 `http_request`/`local_exec` → 结构化调用**真实执行**（审计留痕 `HTTP_BLOCKED`） | **FAILED**（`tools=set()`） | PASSED |
| t7b | 工具已下发时 DSML 不被静默 COMPLETED（解析→执行） | **FAILED**（`unknown_tool:['http_request']`） | PASSED |

- before 日志：`semantics_before_33d0040.log`（`3 failed, 6 passed`）
- after 日志：`semantics_after_cbb5c22.log`（`9 passed`）

复跑方式（reviewer 一条命令重建 before 树）：

```bash
cd <repo>
git worktree add --detach .worktrees/t_9208f9bd_before 33d0040
cp <fix-worktree>/tests/test_v135_tools_allowed_default.py .worktrees/t_9208f9bd_before/tests/
cd .worktrees/t_9208f9bd_before && PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest \
  -o addopts="" -q tests/test_v135_tools_allowed_default.py     # 3 failed, 6 passed
```

t7b 的 before 失败头就是根因链路的原文：

```
WARNING runtime.flash_runner: text tool intent detected forms=['dsml'] parsed_tools=['http_request']
WARNING runtime.flash_runner: unresolved tool intent: {'reason': "unknown_tool:['http_request']", ...}
```

（工具没下发 → 解析出的调用名不在已下发集合里 → 按未知工具 fail-closed → 未完成。）

## 3. 三态语义回归

`test_t1_*` / `test_t3_*` / `test_t4_*` 在**解析器**与 **ToolSelector** 两层同时钉住：

- 键缺失 / `null` → `resolve_authorized_tools(...) is None` → 全量通过（`denied` 仍生效）；
- `[]` → `frozenset()` → `not_authorized` 全部剔除（fail-closed，**不得**再被 `or None` 化成放行）；
- `[names]` → 仅白名单内工具；白名单外的工具既不入 Schema 也不许 `guard()` 通过；
- 目录级同源：`build_channel_tool_payloads` 对三态给出与执行集一致的结论。

## 4. 存量配置兼容（实测，不改存量）

只读探针 `scripts/probe_stored_allowed.py` 扫部署环境 PG（`public` schema）里
`fa_config_templates` / `fa_config_versions` 的 body：

```
== templates: 6 rows
   allowed_empty(ALL_BANNED): 5
   allowed_whitelist(1): 1
   global template: name='company-default' shape=allowed_empty(ALL_BANNED)
== versions: 248 rows
   allowed_empty(ALL_BANNED): 181
   allowed_missing(unrestricted): 1
   allowed_whitelist(1): 33
   ...（2/3/4/7 各若干）
```

结论：**公司默认模板与 181/248 个历史版本仍是 `allowed=[]`**。修复只改「新生成的默认
配置」，不动任何已落库 body —— 这些配置合并后仍判全禁（`test_t5_*` 用
`config_merge.resolve_effective_config` + `resolve_authorized_tools` 逐层验证），
需要人类在自己的环境里显式纠正（见 §7）。

## 5. 定向回归

命令（worktree 根，PG 隔离 schema）：

```bash
FA_SECRET_DIR=/opt/data/projects/flash-agent/secret PYTHONPATH=$PWD \
  <repo>/.venv/bin/python -m pytest -o addopts="" -q \
  tests/test_config_center.py tests/test_console_api.py \
  tests/test_cm003_cm006_runtime_filters.py tests/test_cm003_r1_fixes.py \
  tests/test_cfg008_canary_rollout.py tests/test_audit_aud004_005.py \
  tests/test_aud004_005_review_r1_fixes.py tests/test_def017_template_crud.py \
  tests/test_v131_http_channel_catalog.py tests/test_ui12_runner_policy.py \
  tests/test_fr013_test_center.py tests/test_openapi_contract_sync.py
```

结果：`133 passed, 1 skipped`（1 skipped 为批次内 openapi 契约用例的工作目录参数，
单跑 `tests/test_openapi_contract_sync.py` → `2 passed`）。

## 6. 契约 md5（不变）

`schema` 未改、路由未改，OpenAPI 契约与 v1.3.4 基线同值：

```
42d6b6dfa492eb8512bd6fcdd460cb0d  openapi_after.json（本卡重新导出，113 paths）
42d6b6dfa492eb8512bd6fcdd460cb0d  docs/contracts/openapi.json（仓库副本）
42d6b6dfa492eb8512bd6fcdd460cb0d  项目级 docs/contracts/openapi.json
42d6b6dfa492eb8512bd6fcdd460cb0d  前端镜像 tests/contract-snapshot/openapi.json
```

（配置 JSON Schema 与默认值函数不进入 OpenAPI；`tools.allowed` 的**类型**仍是
`array`，省略该键在契约上一直是合法的。）

## 7. 现网改配置指引（给人类，非本卡改动）

已经落库 `allowed: []` 的模板/版本不会被本卡自动修正，需要显式改：

1. **删掉 `tools.allowed` 键**（推荐）= 不限制，启用什么就下发什么：
   ```json
   {"tools": {"denied": [], "max_tools_per_request": 16,
              "http_request": {"enabled": true}}}
   ```
2. **加白名单**（最小授权，生产更稳）：`"allowed": ["http_request", "local_exec"]`。
3. **不要写 `"allowed": null`**：运行时解析器把 `null` 当「不限制」，但 Console 的
   JSON Schema 里 `tools.allowed` 类型是 `array`，`null` 会被 `config_errors` 拒绝
   （实测见 `null_allowed_probe.txt`：`tools/allowed: None is not of type 'array'`）
   —— 想让「不限制」生效就删键。
4. 改完发布后确认下发：生效配置里 `tools.allowed` 不存在，且通道/`/v1/execute`
   的工具目录非空（或看审计里是否还有 `UNRESOLVED_TOOL_INTENT`）。

## 8. 全量 PG 矩阵（0 failed）

命令（worktree 根，每用例独立 schema）：

```bash
FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
JUNIT_DIR=$PWD/docs/evidence/v135_tools_allowed \
PYTHON=<repo>/.venv/bin/python scripts/test_matrix.sh postgres
```

结果（`postgres_matrix.log` / `postgres_matrix.xml`）：

```
2665 passed, 8 skipped, 1 warning in 1438.16s (0:23:58)     # matrix_exit=0
junit: tests=2673 failures=0 errors=0 skipped=8
```

与基线对账：`33d0040` 证据包记 2656 passed / 8 skipped（2664 例）；本卡 2673 例 =
**+9 条本卡新例、0 丢例**（junit 里 `test_v135_tools_allowed_default` 正好 9 条）。

## 9. 凭据零泄漏自检

`scripts/leak_check.py`（读 `secret/*.env` 口令真值，扫本卡源码/用例/证据包）：

```
secret_values=6
hits=0
verdict=NONE
```

## 10. 边界声明

- 仅改「默认值函数 + 语义守护用例」；`runtime/tool_runtime.py`（三态实现）、
  `runtime/channel_tools.py`（selector）行为不变，未修改。
- 不改任何已落库配置（无数据迁移）。
- 前端侧默认模板/表单镜像由另卡处理。

## 11. 工程日志

1. 从 `33d0040` 开独立 worktree（`.worktrees/t_9208f9bd`，分支
   `v1.3.5/tools-allowed-default`）；主仓/main 未动。
2. 读锚点核实根因：`config_schema.py:737`（默认 `allowed=[]`）→
   `tool_runtime.py:138-151`（`None`/`[]`/白名单三态）→
   `channel_tools.py::channel_tool_selector`（同源过滤）。全仓 grep 确认**没有**任何
   代码直接按下标读 `config["tools"]["allowed"]`（都走 `resolve_authorized_tools`），
   因此省略键不会引发 KeyError。
3. 修复 `default_runtime_config()`：省略 `allowed` 键（提交 `cbb5c22`）。
4. 新增 `tests/test_v135_tools_allowed_default.py`（9 例，覆盖证伪/三态/存量/端到端）。
5. 基线 worktree（`33d0040`）跑同文件：`3 failed, 6 passed`；修复后 `9 passed`。
6. 定向回归 12 个配置/契约相关文件：`133 passed, 1 skipped`；`test_openapi_contract_sync`
   单跑 `2 passed`。
7. 重新导出 OpenAPI：113 paths，md5 `42d6b6df…`，与仓库副本/项目级副本/前端镜像**四份一致**，
   且与 v1.3.4 基线同值（schema 未变，符合预期）。
8. 存量核实：只读探针扫部署环境 PG → 公司默认模板与 181/248 历史版本仍是
   `allowed=[]`（不改存量，给人类改配置指引）。
9. 全量 PG 矩阵：`2665 passed, 8 skipped, 0 failed`（1438s，junit 2673 例）。
10. 凭据自检：`secret_values=6 hits=0 verdict=NONE`。
11. 顺手纠正 `tests/test_ui12_runner_policy.py` 里一句过时注释（旧默认 `allowed=[]`
    的说法已不成立），不改任何断言。

