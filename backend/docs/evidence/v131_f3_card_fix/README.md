# v1.3.1 F3 P1 FIX 证据包（t_a034411f）：审查 4 MINOR 修净

- 基线：`v1.3.1/f3-card` @ **dc08f02**（审查 `t_084c3f6a` approved）
- 本卡分支：`v1.3.1/f3-card-fix` @ `.worktrees/t_a034411f`
- 审查报告：`docs/code_review_report_v131_f3_card_be_r1.md` §5 缺陷清单
- 工程日志：`docs/fix_log_backend_v131_f3_card_fix_20261130.md`

## 1. 四个 MINOR 与代码锚点

| # | 缺陷 | 修复锚点 | 证伪用例 |
|---|---|---|---|
| MINOR-1 | 四眼/自批防护未实现，fix_log 口径失真 | `WeComConfig.require_four_eyes`（契约键，默认 false）＋ `self_approval_forbidden()` ＋ `_handle_approval_command` 前置判定（卡片/文本同一入口）；`SELF_APPROVAL_FORBIDDEN` → `approval_self_forbidden` 卡片态 | `tests/test_v131_f3_card_fix.py::test_card_self_approval_denied_when_four_eyes_enabled`、`..._text_command_self_approval_denied_...`、`..._allowed_when_flag_off`、`test_require_four_eyes_is_contract_setting_and_roundtrips`、`test_self_approval_decision_maps_both_sides_through_approvers` |
| MINOR-2 | 部署文档台账路径写成不存在的 `$FA_RUNTIME_DATA_DIR` | `docs/deployment/05_runtime.md` → `$FA_RUNTIME_STATE_DIR/channels/<name>/wecom_card_events.json`（与 `runtime/service.py:665` + `manager._start` 一致） | `test_deployment_docs_use_real_runtime_state_dir_for_card_events` |
| MINOR-3 | 刷新/补发复用同一 `task_id`（真机同 bot 不可重复） | `ApprovalStore.allocate_card_task()`（`card_task_seq` 单调落盘）＋ `card_followup_task_id()`；`_refresh_one_approval_card` / `_finish_card_followup` 改发**派生新 id**；根卡过滤防重复扇出；Mock 网关补 `duplicate_task_id → 40058` | `test_refresh_derives_new_task_ids_each_time`、`test_slow_decision_followup_uses_new_task_id`、`test_mock_gateway_rejects_duplicate_task_id_and_accepts_derived`、`test_followup_task_id_is_derived_and_distinct` |
| MINOR-4 | `_atomic_write` 未 fsync 目录 | `_fsync_directory()`；`_atomic_write` = 临时文件 → fsync(file) → rename → **fsync(dir)** | `test_atomic_write_fsyncs_parent_directory_after_rename` |

## 2. 证伪：基线红 → 修复绿（reviewer 口径：自写探针，不改被测树）

`probe.py` 同一条探针跑两棵树（`before` = dc08f02 detached worktree，`after` = 本分支）：

| 树 | 结果 | 证据 |
|---|---|---|
| before（dc08f02） | **6/6 FAIL**（SETTING_MISSING / 刷新与补发同 task_id / Mock 接受重复 task_id / 仅 file fsync / 文档含坏变量） | `probe_before.log` |
| after（本分支） | **6/6 PASS** | `probe_after.log` |

关键事实（after）：`status=approval_self_forbidden approval=pending executed=False`；
`sent=['…uuid…#r1'] original=…uuid…`；`second send rejected: errcode=40058 duplicate task_id`；
`fsync_kinds=[False, True]`（文件 + 目录）；`bad_var=False real_path=True`。

## 3. 门禁

| 门禁 | 命令要点 | 结果 | 证据 |
|---|---|---|---|
| 定向回归（19 文件，PG16 隔离 schema） | `pytest` 19 相关文件 | **287 passed / 0 failed**（73.61s） | `targeted_pg.log` |
| 全量 PG 矩阵 | `-m "not sqlite_only"`，真实 PG16，每用例独立 `t_<hex>` schema | **2539 passed / 8 skipped / 0 failed / 0 errors**（1330.31s，`MATRIX_RC=0`） | `pg_matrix_after.log`、`pg_matrix_after.xml`（junit `tests=2547 failures=0 errors=0 skipped=8`） |
| 契约 | `scripts/export_openapi.py` 重导两副本 | md5 **`69798ce300af010d79151a426721ba30`** ×2，112 paths（仅 +`require_four_eyes`，15 行 diff） | `contract_md5.txt`、`contract_export.log` |
| 凭据 | 本卡改动面 + 证据文件 vs `secret/*.env` | credential_values=5 / **credential_hits=0**（identifier 命中=测试账号名，非凭据） | `credscan.txt`（扫描器 `credscan.py`，只输出计数/指纹） |

**8 skipped 全部与环境有关、非本卡引入**（7 条 `pg_dump/pg_restore` 客户端缺失：
`test_c04_upgrade`/`test_console_api::test_backup_endpoints`/`test_operation_idempotency`/
`test_pg_backup`×3/`test_sec005_audit_before_after`；1 条 64 位平台符号位不可复现：
`test_fs_guard::test_f_type_read_is_unsigned`）——与基线 dc08f02 的 8 skipped 同集。

采集数 2547 = 基线 2536 + 本卡新增 11 用例（`tests/test_v131_f3_card_fix.py`）。

## 4. 复现

```bash
git -C backend/flash-agent-backend worktree add -b v1.3.1/f3-card-fix <wt> dc08f02
cd <wt> && PYTHONPATH=$PWD <主仓>/.venv/bin/python -m pytest -o addopts="" \
    -p no:cacheprovider tests/test_v131_f3_card_fix.py tests/test_v131_f3_card.py -q
# 证伪探针（before/after 各跑一次；before 需 dc08f02 detached 树）
PYTHONPATH=<tree> python docs/evidence/v131_f3_card_fix/probe.py
```

> PG 矩阵需 `FA_TEST_PG_URL`（由 `secret/pg.env` 组合，不落明文；见 `scripts/test_matrix.sh`）。
