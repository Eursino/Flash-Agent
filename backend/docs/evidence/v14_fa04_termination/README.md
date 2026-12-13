# FA-04 终止语义修复证据

## 基线与范围

- 分支：`v1.4/fa04-termination`；基线 `0e098e8`（FA-02 已合入）。
- worktree：`backend/flash-agent-backend/.worktrees/v14-fa04`。
- 仅修复显式零预算、流结束语义、Runner 收尾与残缺工具参数拒绝；未引入 `task_status` / `task_reason` / `evaluation_basis`（FA-05）、L4 `execution_profile`（FA-03）或事件流（FA-06）。

## 三项修复

| 项目 | 实现 | 证据 |
|---|---|---|
| 零预算 | `resolve_effective_budget` 仅在 `None` 时回退；`max_model_calls=0` 从 API 校验、ModePolicy、StrictModelBudget 到 Runner 全链生效；零工具预算撤 Schema、`tool_choice=none`、审批/执行前拒绝 | `before.log` / `after.log`；`zero_budget_after.log` |
| 流结束 | Provider 原始 `finish_reason` 初始为 `None`，单独记录 `[DONE]`；无结束原因且无协议标记的 EOF 标记 `stream_incomplete`；`length` 标记截断 | `stream_after.log`；`after.log` |
| Runner 收尾 | 截断/流不完整在文本工具兜底与执行前终止；新增 `output_truncated` / `stream_incomplete` / `invalid_tool_arguments`；残缺参数不进入执行器；逐请求保留原始结束原因 | `tests/test_fa04_termination.py`；`fa04_focused.log` |

`model_finish_reason` 暴露最后一次请求的原始原因，`metadata.model_finish_reasons` 保留每次真实请求（含失败恢复请求）的原始原因；Runner `state` / `stop_reason` 仍只表达技术终止语义。

## Before / After

同一组 14 个用例在基线代码上先运行新断言，再在修复后运行：

- `before.log` / `before.xml`：**14 failed / 0 passed**。
- `after.log` / `after.xml`：**14 passed / 0 failed**。
- `summary.json` 逐用例记录 before/after 状态，可由 `collect_summary.py` 离线重建。

## 验证数字

- FA-04 新用例 + FA-01 全套件 + 构建器套件 + Runner 套件：**66 passed**（`fa04_focused.log`）。
- spec §8.1 定向六文件：**81 passed**（`targeted_regression.log`）。
- 审批/预算回归：**13 passed**（`approval_budget_regression.log`）。
- 全量 PG 矩阵：**2789 tests = 2781 passed + 8 skipped，0 failed / 0 errors**，耗时 **1328.30s（22:08）**（`postgres_matrix.log` / `matrix/postgres_matrix.xml`）。
- 8 个 skip 均为既有环境限制：7 个缺 `pg_dump` / `pg_restore` 客户端，1 个为 64 位平台无法复现符号位问题；逐条原因见 `summary.json`。
- 静态检查：**17 个 Python 文件，语法错误 0，超 110 字符行 0**（`static_check.json`）；本环境未安装 ruff。
- 新增 diff 行安全扫描：**324 行，0 命中**（`security_scan.json`）。
- 真实凭据扫描：`secret/pg.env` 的 **3 个 PASSWORD 真值**扫描改动代码、测试、证据、矩阵 XML 与项目工程日志共 **44 文件，0 命中**（`secret_scan.json`）。
- `git diff --check 0e098e8 -- runtime tests`：exit 0（`diff_check.log`）；原始日志/补丁作为证据保留其原始空白，不纳入源码 whitespace 门禁。

## 契约核查

已重导仓库级、项目级与前端镜像三份 OpenAPI；三份 SHA-256 均为：

`69969d2367a311cdc1ea5d589d55dbe1890dd0875cd3035e881e082716ec2bb0`

本次改动是 Runtime 请求约束与结果字段，Console OpenAPI 未发生变化；前端契约镜像无需同步改写。

## 矩阵环境

- Python **3.13.5**；PostgreSQL **16.16 (Debian 16.16-1.pgdg12+1)**。
- `FA_TEST_PG_URL` 由 `secret/pg.env` 的 owner 分量构造，仅注入测试子进程；每用例独立 schema，执行 `-m 'not sqlite_only'`。
- 宿主机项目容器 **0**；未启动容器；真实模型 / 企微 / ERP 连接 **0**。详见 `environment.json`、`discipline_check.json`。

## 复跑入口

以下脚本默认只输出 JSON 到 stdout；只有显式传 `--output` 才写文件，因此复跑不会改写归档证据。

```bash
# before/after 同组探针（在对应基线与修复 worktree 分别运行）
# JUnit 输出落在库外，避免改写已归档证据
PYTHONPATH="$PWD" \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python -m pytest \
  -o addopts="" -q --junitxml="${TMPDIR:-/tmp}/fa04_before.xml" \
  tests/baseline_v14/test_characterization.py::test_zero_round_override_is_honored \
  tests/baseline_v14/test_characterization.py::test_nonempty_truncated_or_unterminated_stream_is_incomplete \
  tests/test_fa04_termination.py \
  tests/test_conversation_builder.py::test_zero_budget_fallback_is_kept_at_single_resolution_point \
  tests/test_conversation_builder.py::test_run_request_uses_same_budget_defaults_and_generation

# 离线重建计数
PYTHONPATH="$PWD" \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_fa04_termination/collect_summary.py

# 静态与新增 diff 行扫描
PYTHONPATH="$PWD" \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_fa04_termination/static_check.py
PYTHONPATH="$PWD" \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_fa04_termination/scan_diff_security.py

# 真实凭据值扫描（只读，不打印真实值）
PYTHONPATH="$PWD" \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_fa04_termination/scan_credentials.py
```

工程日志：项目级 `docs/project_engineering_log.md` 追加 FA-04 条目。
