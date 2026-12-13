# MINOR-2 快照新旧治理清单

- 重跑命令：`FA01_RECORD_EVIDENCE=1 PYTHONPATH="$PWD" <backend>/.venv/bin/python -m pytest -o addopts="" -q --junitxml=docs/evidence/v14_fa04_fix_r1/minor2_record.xml tests/baseline_v14`
- 重跑结果：**19 passed / 0 failed / 0 errors**（`minor2_record.log` / `minor2_record.xml`）。

## 删除的旧名快照（3）

- `zero_budget_swallowed.json`
- `stream_length_completed.json`
- `stream_eof_completed.json`

## 入库的新名快照（3）

- `zero_budget_honored.json`：显式 0 保留为工具轮次上限 0，1 次模型请求、0 次工具执行。
- `stream_length_incomplete.json`：`incomplete` / `output_truncated`，`succeeded=false`。
- `stream_eof_incomplete.json`：`incomplete` / `stream_incomplete`，`succeeded=false`。

## 保持字节不变的快照（5）

- `direct_api_messages_only.json`
- `l4_complex_explicit_tools.json`
- `l4_complex_without_tools.json`
- `wecom_complex_complete.json`
- `wecom_fast_tool_partial.json`

前后 SHA-256 分别见 `minor2_snapshot_hashes_before.txt` / `minor2_snapshot_hashes_after.txt`；上述 5 份哈希完全一致。治理后目录保留 8 份 JSON，旧名 0 份、新名 3 份，不存在双份误导。
