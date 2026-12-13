# 工程日志 — [v1.4.0][FA-03 微修·D1] N1 用例补正向工具断言

## 元数据

- 任务：`t_a403e8cd`
- 角色：backend_dev
- 仓库：`backend/flash-agent-backend/.worktrees/v14-fa03`
- 分支：`v1.4/fa03-equiv-l4`
- 基线：`a81581d`
- 权威审查报告：`docs/code_review_report_fa03_delta_r2.md` §新 MINOR

## 执行摘要

按“1 行级、禁扩大”要求仅补测试正向断言，生产代码零改动。N1 的企微与等价 L4 两侧均钉住 `company_query_list` 真实发现；同源自查发现并补强两个同构用例，防止工具目录两侧同空导致空洞通过。

## 断言清单

1. `test_runtime_equivalent_write_tool_gate_uses_effective_channel_config`：新增企微与 L4 各 1 条 `company_query_list` 正向断言。
2. `test_runtime_equivalent_write_tool_gate_matches_wecom`：新增关闭写审批分支企微与 L4 各 1 条 `company_query_list` 正向断言。
3. `test_runtime_equivalent_local_tool_catalog_matches_wecom`：新增企微与 L4 各 1 条 MCP `company_query_list` 正向断言。

自查排除项：legacy-shape 属字段缺席契约；显式零工具属预期空目录；pinned-local 已有精确非空列表，均不属“仅负向工具发现”同源问题。未找到独立命名的 PROBE_B/C 测试文件，R1 的工具面对应关系由上述对等用例覆盖。

## 证伪与还原

- 在 `runtime/channel_tools.py::build_channel_tool_specs` 入口临时增加 `return []`，模拟发现链静默返回空。
- 定向执行上述 3 个用例：**3 failed**，失败点均为新增或既有正向工具断言；N1 明确报 `assert 'company_query_list' in []`。
- 补丁：`docs/evidence/v14_fa03_fix_d1/discovery_empty_mutation.patch`。
- 验后 `git checkout -- runtime/channel_tools.py`，生产文件 diff 为空。
- 还原后再次执行 `tests/test_fa03_runtime.py`：**29 passed / 0 failed / 0 errors**。

## 验证与纪律

- 仅定向执行改动用例所在文件，未重跑全量矩阵/聚焦全套。
- 宿主机零项目容器；Provider/ERP 均为进程内 loopback 替身。
- 证据目录：`docs/evidence/v14_fa03_fix_d1/`。
- 凭据扫描结果见该目录 `credential_scan.json`（真实 PASSWORD 值不落盘、不输出）。
- 最终提交仅添加本卡测试、证据与工程日志路径。
