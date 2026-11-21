# DEF-014 / DEF-013 / INFO-06 变异验证记录（2026-11-21）

每个变异都在**修复后的树**上做「把修复改回旧行为」的单点改动，跑对应用例，确认用例
真的会红（防止写了用例但断言不咬人），随后 `cp` 还原并跑全量确认全绿。

| # | 变异（把修复改回旧行为） | 命令 | 结果 | 日志 |
| --- | --- | --- | --- | --- |
| 1 | `wecom.py::_respond` 回包体由 `stream_body(segment)` 换回 `{"msgtype":"text","text":{...}}`（DEF-014 原缺陷） | `pytest tests/test_def014_wecom_reply_protocol.py tests/test_wecom_channel.py tests/test_wecom_runtime_wiring.py` | **5 红**：`test_manager_keeps_replying_with_official_stream`、`test_long_connection_responds_with_original_req_id_and_dedupes`、`test_inbound_callback_responds_with_original_req_id`、`test_duplicate_callback_is_not_reprocessed`、`test_write_task_requires_approval_then_executes_once` | `mutation1_reply_type_text.log` |
| 2 | `wecom.py::run_once` 恢复 `if outcome != "ok": break`（回包被拒即断链） | `pytest tests/test_def014_wecom_reply_protocol.py` | **2 红**：`test_respond_rejection_keeps_long_connection_alive`、`test_manager_stays_connected_after_rejected_reply` | `mutation2_break_on_reject.log` |
| 3 | `mock_wecom.py` 恢复旧行为「放过任意 msgtype」（镜像失真，缺陷漏网的原因） | `pytest tests/test_def014_wecom_reply_protocol.py` | **3 红**：`test_mock_rejects_text_reply_with_40008`、`test_mock_rejects_stream_reply_missing_finish`、`test_manager_stays_connected_after_rejected_reply` | `mutation3_mock_accepts_text.log` |
| 4 | `fleet.py` 恢复 `effective_config_sha256 == version.body_sha256`（DEF-013 旧口径） | `pytest tests/test_def013_fleet_config_status.py` | **1 红**：`test_config_status_applied_with_channels`（channels 存在 → 恒 pending，复现缺陷） | `mutation4_fleet_old_sha.log` |
| 5 | `config_m2.py` 恢复无条件 `accepted/config_pending`（INFO-06 旧行为） | `pytest tests/test_info06_noop_rollback.py` | **1 红**：`test_noop_rollback_reaches_terminal_state_immediately` | `mutation5_info06_old.log` |
| 6 | 收尾会话复验：`mock_wecom.py` 恢复「放过任意 msgtype」（同变异 3） | `pytest tests/test_def014_wecom_reply_protocol.py` | **3 红**：`test_mock_rejects_text_reply_with_40008`、`test_mock_rejects_stream_reply_missing_finish`、`test_manager_stays_connected_after_rejected_reply`；还原后 6 passed | `mutation6_fresh_mock_validation.log` |

还原后全量回归：`591 passed, 1 skipped`（`full_pytest.log`，`-o addopts=""` 输出重定向后读摘要）。
