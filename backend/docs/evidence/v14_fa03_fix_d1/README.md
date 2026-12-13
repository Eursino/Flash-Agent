# FA-03 微修 D1：N1 正向工具断言

## 范围

仅测试断言增量，零生产改动。基线 `a81581d`，分支 `v1.4/fa03-equiv-l4`。

- `test_runtime_equivalent_write_tool_gate_uses_effective_channel_config`：企微与等价 L4 均补 `company_query_list` 正向断言。
- 同源自查补强：
  - `test_runtime_equivalent_write_tool_gate_matches_wecom`：关闭写审批的企微/L4 两侧均确认读工具存在，避免两侧同空通过。
  - `test_runtime_equivalent_local_tool_catalog_matches_wecom`：企微/L4 两侧均确认 MCP 读工具存在，避免两侧同空通过。
- 其余新增断言已核对：legacy-shape 用例属于正向形状校验（`passed=true` + 旧字段缺席）；显式零工具用例期望空目录；pinned-local 用例已有精确非空列表；不属于仅负向的工具发现链用例。

## 验证

| 项目 | 结果 | 证据 |
|---|---|---|
| 改动用例所在文件 | 29 passed / 0 failed / 0 errors | `targeted_runtime_after_restore.{log,xml,exit_code}` |
| 空发现链变异 | 3 failed / 0 passed，全部命中正向工具断言 | `discovery_empty_mutation_red.{log,xml,exit_code}` |
| 变异补丁 | `build_channel_tool_specs` 入口临时 `return []` | `discovery_empty_mutation.patch` |
| 还原 | `git checkout -- runtime/channel_tools.py` 后 diff 为空；随后整文件复跑 29 passed | `targeted_runtime_after_restore.*` |
| 凭据扫描 | 见 `credential_scan.json` | 真实 PASSWORD 值只用于比对、不输出 |

复跑命令：

```bash
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts='' tests/test_fa03_runtime.py -q
```

未重跑全量矩阵或聚焦全套；宿主机零项目容器，Provider/ERP 均为进程内 loopback 替身。
