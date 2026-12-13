# FA-03 修复 R1 证据包

任务 `t_c76b9047`；分支 `v1.4/fa03-equiv-l4`；审查基线 `06e6d90`；五项修复 HEAD `c4af608`。

## 逐项修复与 before/after

| 项目 | commit | 修前证据 | 修后证据 | 状态 |
|---|---|---|---|---|
| MAJOR-1 默认 Profile | `efa97d0` | `fa03_fix_m1_red.{log,xml}`：2 failed，下发请求 `profile_id=None` | `fa03_fix_m1_green.{log,xml}`：2 passed，路由与 Console→plane→Runtime 端到端均继承 applied Profile | 清零 |
| MAJOR-2 工具面同源 | `d417b6e` | `fa03_fix_m2_red.{log,xml}`：2 failed，等价 L4 缺 `local_exec` 且错误下发写工具 | `fa03_fix_m2_green.{log,xml}`：2 passed；`fa03_fix_m2_regression.{log,xml}`：41 passed | 清零 |
| MINOR-1 旧结果形状 | `99c36ef` | `fa03_fix_n1_red.{log,xml}`：1 failed，旧形状出现 `visible_tools` | `fa03_fix_n1_green.{log,xml}`：27 passed；`fa03_legacy_shape_before/after.json` 字节相等 | 清零 |
| MINOR-2 可复现证据 | `4a15d0b` | `fa03_fix_n2_red.{log,xml}`：1 failed，比较器模块缺失 | `fa03_fix_n2_green.{log,xml}`：1 passed；`fa03_fix_n2_final_replay.{log,xml}`：1 passed，库外重放不写归档 | 清零 |
| MINOR-3 pinned 路径 | `c4af608` | `fa03_fix_n3_red.{log,xml}`：1 failed，Schema 预算下 `local_exec` 未 pinned | `fa03_fix_n3_green.{log,xml}`：28 passed，privileged local tool 保持 pinned | 清零 |

JUnit 离线汇总见 `fa03_fix_probe_summary.json`；MAJOR-2 目录构造调用点对照见 `same_source_check.md`。

## 方案决策

### MAJOR-1

选择审查建议的 Console 侧继承方案：当 `execution_profile=runtime_equivalent` 且请求未显式选择 Profile 时，将生效配置的 `body.profile.profile_id` 写入下发请求。这样 Runtime 继续执行严格的 Profile 快照校验，不放宽 `None` 语义，同时保证“配置含 Profile、未显式选 Profile”的等价 L4 与企微使用同一 Profile 修订。

### MAJOR-2

等价 L4 与企微共用 `build_local_tools`，统一构造 `extra_specs=[*_local_tools(...)]`，写工具开关统一为 `write_tools_allowed() or write_approval_required`，不再硬编码 `True`。目录构造调用点已对照检查，除既有 pinned 与上述同源参数外无第三处分叉。

### MINOR-1

`visible_tools`、`effective_budget`、`differences`、`model_source`、`zero_tool_reason`、`display_note` 六个字段仅在提供 `execution_profile` 时输出。R1 归档的 `fa03_legacy_shape_before/after.json` 是 476 B 的历史字段投影，不能用于复核计时叶排除；R2 已补入库探针、完整 23 键产物与逐叶比较器，见 `docs/evidence/v14_fa03_fix_r2/README.md`。修复后完整结果与 `d985719` 基线逐叶相等，仅四个精确计时叶不同。

### MINOR-2 / MINOR-3

T02/T03 重放产物改写到库外 `${TMPDIR:-/tmp}/fa03_t02_t03_probe.json`；比较器仅排除 `profile.wecom.sha256` 与 `profile.equivalent.prompt_hash` 两个含 loopback 端口的易变叶子。MAJOR-2 修复后 local spec 可达，保留并通过 pinned 路径用例证明 `pinned_tool_names` 生效。

## 验证数字

- 聚焦回归：**221 passed**（既有 214 + 本卡新增 7），0 failed / 0 skipped，108.30s；`fa03_fix_focused.{log,xml}`。
- 契约护栏：**6 passed**；`fa03_fix_contract.{log,xml}`。
- FA-04 定向回归：**13 passed**；`fa03_fix_fa04.{log,xml}`。
- MAJOR-2 相关回归：**41 passed**；`fa03_fix_m2_regression.{log,xml}`。
- 全量 PG 矩阵：**2869 tests = 2861 passed + 8 skipped**，**0 failed / 0 errors**，1398.83s（0:23:18）；原始日志与 JUnit 为 `postgres_matrix.log` / `postgres_matrix.xml`，权威汇总为 `postgres_matrix_summary.json`。8 个 skip 均为既有环境限制（7 个 pg_dump/pg_restore 客户端不可用，1 个 64 位符号位探针不适用）。
- 真实凭据扫描：**57 files / 3 PASSWORD values / 0 hits**，结果 PASS；报告 `credential_scan.json`。

## 矩阵环境与命令

- 工作树：`backend/flash-agent-backend/.worktrees/v14-fa03`
- 解释器：主仓 `.venv/bin/python`（Python 3.13.5）
- 数据库：PostgreSQL `192.168.112.55`，每用例独立 schema；连接串由 `secret/pg.env` 分量在子进程内构造
- 宿主机零项目容器；零真实外部模型 / 企微 / ERP 连接；Provider/ERP 均为进程内 loopback 替身

```bash
WT=/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/v14-fa03
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
cd "$WT"
PYTHON="$PY" \
FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
JUNIT_DIR=/opt/data/profiles/backend_dev/cache/scratch/fa03_fix_matrix \
  scripts/test_matrix.sh postgres -q -p no:cacheprovider
```

## T02/T03 重放

```bash
FA03_OUT="${TMPDIR:-/tmp}/fa03_t02_t03_probe.json" \
  PYTHONPATH=$PWD $PY -m pytest -o addopts="" -q scripts/probes/fa03_equivalence_probe.py
$PY scripts/probes/fa03_compare_probe.py \
  docs/evidence/v14_fa03_equiv_l4/t02_t03_probe.json \
  "${TMPDIR:-/tmp}/fa03_t02_t03_probe.json"
```

预期探针 1 passed、比较器 exit 0 且 `equal=true`；重放不得改写库内归档。

## Legacy-shape 重放（R2 补齐）

R1 的两份 476 B JSON 是历史字段投影。完整 23 键产物、入库探针与逐叶比较器见 `docs/evidence/v14_fa03_fix_r2/README.md`；复跑入口为 `scripts/probes/fa03_legacy_shape_probe.py` 与 `scripts/probes/fa03_compare_legacy.py`，`FA03_LEGACY_OUT` 必须指向库外。

## 边界

本轮只完成五项已提交修复的矩阵、扫描与证据收尾，没有重写实现、没有重跑已绿的聚焦/契约套件，也没有进入 FA-05/06 的 `task_status` / 事件流范围。
