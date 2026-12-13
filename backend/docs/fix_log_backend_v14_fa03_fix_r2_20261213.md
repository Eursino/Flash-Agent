# 工程日志 — [v1.4.0][FA-03 微修·R2] 2 项新 MINOR 清零

## 元数据

- 任务：`t_680b1b99`
- 角色：backend_dev
- 仓库：`backend/flash-agent-backend/.worktrees/v14-fa03`
- 分支：`v1.4/fa03-equiv-l4`
- 审查基线：`7eb2a1a`
- N1 检查点：`a2b94f2`
- N2 检查点：`cf5f33c`
- 权威审查报告：`docs/code_review_report_fa03_r2.md` §新 MINOR

## 执行摘要

本卡仅处理 R2 新增 N1/N2，均为测试与证据层问题。生产代码零改动，未重写 R1/R2 已闭环修复与探针，未重跑全量矩阵，未进入 FA-05/06。

## N1：配置派生写审批关闭分支

- 新增 `test_runtime_equivalent_write_tool_gate_uses_effective_channel_config`。
- 生效配置使用 `channels[].settings.write_approval_required=false`，请求显式移除 `test_options`。
- 等价 L4 与企微均不下发 `contract_create`，工具列表一致。
- 正常代码：**1 passed**。
- 临时变异 `write_tools_enabled = write_tools_allowed() or True`：**1 failed**，失败点为 `contract_create` 仍出现在 L4 可见工具列表；验后生产文件还原，`git diff` 为空。
- 证据：`docs/evidence/v14_fa03_fix_r2/n1_*`。

## N2：legacy-shape 证据可复现

- 入库 `scripts/probes/fa03_legacy_shape_probe.py`：输出完整 `RuntimeTestExecutor.run()` 结果，拒绝把 `FA03_LEGACY_OUT` 写回仓库。
- 入库 `scripts/probes/fa03_compare_legacy.py`：完整 dict 逐叶比较，空 list/dict 也作为结构叶；只允许四个精确计时叶不同，并报告计时叶存在性、差异、原始哈希与去计时哈希。
- 新产物保留完整 23 键与四个计时叶：`legacy_shape_base_d985719.json`、`legacy_shape_before_06e6d90.json`、`legacy_shape_after.json`。
- `d985719` vs 修复后：23/23 顶层键、26/26 叶、hard diff=0、`equal=true`。
- `06e6d90` vs 修复后：29/23 顶层键，六个旧字段仅存在于修复前，预期 `equal=false`。
- R1 历史 476 B 投影被新比较器拒绝（缺四个计时叶），证明旧产物不能承担“排除计时叶”的复核。
- README 复跑入口已指向入库脚本；提交后亲自按 README 重放：探针 exit 0、比较器 exit 0、`git status --porcelain` 为 0 行。

## 验证结果

- 新增用例所在文件 `tests/test_fa03_runtime.py`：**29 passed**，0 failed / 0 errors。
- 12 文件聚焦套件：**222 passed**，0 failed / 0 errors，111.68s。
- 全量 PG 矩阵：**未重跑**；R2 已核验 2869 tests / 0 failures / 0 errors。
- 真实凭据扫描：**44 files / 3 PASSWORD values / 0 hits**，结果 PASS；报告 `docs/evidence/v14_fa03_fix_r2/credential_scan.json`。
- 静态检查：两个新增探针 `py_compile` 通过。

## 环境与纪律

- 仅使用进程内 loopback Provider/ERP 替身；聚焦套件使用测试 PostgreSQL，每用例独立 schema。
- 宿主机零项目容器。
- N1/N2 各自完成后立即检查点 commit，只添加本卡路径。
- 最终证据提交只包含本卡证据与工程日志路径。

## 交付

- 证据目录：`docs/evidence/v14_fa03_fix_r2/`
- 证据说明：`docs/evidence/v14_fa03_fix_r2/README.md`
- 工程日志：本文件
