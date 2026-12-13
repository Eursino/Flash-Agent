# FA-03 微修 R2 证据包（N1/N2）

任务 `t_680b1b99`；分支 `v1.4/fa03-equiv-l4`；基线 `7eb2a1a`。本卡只补测试与证据层，生产代码零改动，未重跑全量矩阵，未进入 FA-05/06。

## N1：配置派生写审批关闭分支

新增用例：

```text
tests/test_fa03_runtime.py::test_runtime_equivalent_write_tool_gate_uses_effective_channel_config
```

用例使用生效配置 `channels[].settings.write_approval_required=false`，并显式移除请求中的 `test_options`；等价 L4 与企微均不下发 `contract_create`。

| 验证 | 结果 | 证据 |
|---|---|---|
| 正常代码 | 1 passed | `n1_green.log` / `n1_green.xml` |
| 临时变异 `write_tools_enabled = write_tools_allowed() or True` | 1 failed，失败点为写工具仍可见 | `n1_mutation_red.log` / `n1_mutation_red.xml` |
| 变异补丁与还原 | 补丁留档；验后生产文件 `git diff` 为空 | `n1_mutation.patch` |

N1 检查点 commit：`a2b94f2`。

## N2：legacy-shape 完整产物与可复跑探针

R1 的 `fa03_legacy_shape_before/after.json` 是 476 B 的历史字段投影，不能用于复核“排除 4 个计时叶”。本包改用完整结果产物：

- `legacy_shape_base_d985719.json`：旧客户端基线 `d985719`，23 个顶层键；
- `legacy_shape_before_06e6d90.json`：修复前 `06e6d90`，29 个顶层键；
- `legacy_shape_after.json`：修复后当前分支，23 个顶层键。

三份 JSON 都保留完整 `RuntimeTestExecutor.run()` 结果，包含 `elapsed_ms`、`total_ms`、`ttft_ms`、`ttfv_ms` 四个计时叶，没有字段投影。产物由库外 `FA03_LEGACY_OUT` 生成后复制归档；探针拒绝把输出写回仓库。

比较器 `scripts/probes/fa03_compare_legacy.py` 对完整 dict 逐叶比较（空 list/dict 也作为结构叶），只允许四个精确计时叶不同，并输出计时叶的存在性、差异、原始哈希与去计时哈希：

| 比较 | 结果 | 证据 |
|---|---|---|
| `d985719` vs 修复后 | 23/23 顶层键、26/26 叶、hard diff=0、timing diff=4、`equal=true` | `legacy_shape_base_after_compare.json` |
| `06e6d90` vs 修复后 | 29/23 顶层键；多出 `differences/display_note/effective_budget/model_source/visible_tools/zero_tool_reason` 六个字段；预期 `equal=false` | `legacy_shape_before_after_compare.json` |
| R1 历史投影 vs R1 历史投影 | 缺少四个计时叶，`missing_timing_leaves` 非空，预期 exit 1 | `legacy_shape_projection_rejected.json` |

### 按 README 重放修复后产物

```bash
WT=/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/v14-fa03
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
cd "$WT"

FA03_LEGACY_OUT="${TMPDIR:-/tmp}/fa03_legacy_shape_after.json" \
  PYTHONPATH=$PWD "$PY" -m pytest -o addopts="" -q \
  scripts/probes/fa03_legacy_shape_probe.py

"$PY" scripts/probes/fa03_compare_legacy.py \
  docs/evidence/v14_fa03_fix_r2/legacy_shape_base_d985719.json \
  "${TMPDIR:-/tmp}/fa03_legacy_shape_after.json"
```

预期：探针 `1 passed`；比较器 exit 0、`equal=true`、`hard_diff_count=0`、`timing_diff_count<=4`；重放前后 `git status --porcelain` 均为空。

### 复跑修复前 29 键产物（可选）

```bash
BEFORE="${TMPDIR:-/tmp}/fa03-legacy-before-06e6d90"
BEFORE_OUT="${TMPDIR:-/tmp}/fa03_legacy_shape_before.json"
git worktree add --detach "$BEFORE" 06e6d90
cp scripts/probes/fa03_legacy_shape_probe.py "$BEFORE/scripts/probes/"
(
  cd "$BEFORE"
  FA03_LEGACY_OUT="$BEFORE_OUT" PYTHONPATH=$PWD "$PY" -m pytest \
    -o addopts="" -q scripts/probes/fa03_legacy_shape_probe.py
)
"$PY" scripts/probes/fa03_compare_legacy.py "$BEFORE_OUT" \
  "${TMPDIR:-/tmp}/fa03_legacy_shape_after.json"
# 预期 exit=1：29 键 vs 23 键，六个旧字段仅存在于修复前。
git worktree remove --force "$BEFORE"
```

## 定向验证

- `tests/test_fa03_runtime.py`：**29 passed**，0 failed / 0 errors；`targeted_fa03_runtime.log` / `.xml`。
- 12 文件聚焦套件：**222 passed**，0 failed / 0 errors，111.68s；`focused_regression.log` / `.xml`。
- 全量 PG 矩阵未重跑（R2 已核验 2869 tests / 0 failures / 0 errors）。
- 真实凭据扫描：**44 files / 3 PASSWORD values / 0 hits**，PASS；`credential_scan.json`。
- 两个新增探针 `py_compile` 通过。

## 边界

- 生产代码 diff：0；未改写 R1/R2 已闭环实现与探针。
- 全量矩阵未重跑；R2 已核验 2869 tests / 0 failures / 0 errors。
- 宿主机零项目容器；Provider/ERP 均为进程内 loopback 替身。
