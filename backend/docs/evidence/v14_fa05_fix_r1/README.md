# FA-05 R1 修复证据（1 MAJOR + 4 MINOR）

## 基线与提交

- 基线：`v1.4/fa05-task-status@4dd239b`；复用 worktree `.worktrees/v14-fa05`。
- MAJOR-1：`4b7e77d` — reconciliation 使用 `runtime_store.root`、扫描 `channels/*/wecom_approvals.json`、取消纳入查账触发集合。
- MINOR-1：`0e27ab7` — 正向预置用例业务非 success 时追加 `business_assertion` 失败项，错误包含 actual/expected。
- MINOR-2：`6ea4abe` — 覆盖成功回执但 `purchase_contract_list.customer_id` 与第一步回执不符；旧工具错误用例改为真实名称。
- MINOR-3：`d2c39b6` — Console 夹具改为规格枚举，新增未知枚举原样透传用例。
- MINOR-4：`23c52dd` — 受管 OpenAPI 4 副本逐份路径+MD5，并列明磁盘其余同哈希副本。
- 最终证据提交：见本目录最终 `git log` 与工程日志。

## MAJOR-1 修前红 → 修后绿

三条回归均调用真实 `create_app(store=..., state_dir=None, enable_channels=False)`，经 ASGI `POST /v1/execute` 执行；root 由 `FA_RUNTIME_STATE_DIR` 推导，效果账本放 root，审批台账放 `root/channels/wecom-main/`。

| 用例 | 修前实测 | 修后实测 |
|---|---|---|
| `test_production_entry_reads_effect_ledger_from_runtime_store_root` | `effect_records_checked=False`，断言失败 | checked=True，unknown_effects=1 |
| `test_production_entry_reads_approval_ledger_in_channel_directory` | `approval_records_checked=False`，断言失败 | checked=True，pending_approvals=1 |
| `test_cancelled_production_execution_checks_records_without_retry` | 真实取消后 `task_reason=execution_outcome_unknown`，缺 `reconciliation` | 两类账本均 checked，自动重试=False，账本字节不变 |

- `major_before.log/.xml`：同一生产代码基线 **3 failed / 0 passed**。
- `major_after.log/.xml`：生产修复 + FA-05 Runtime **18 passed / 0 failed**。
- `automatic_write_retry` 仍硬编码 `False`；未增加任何自动重放/回滚路径。

## 4 MINOR

- MINOR-1：`minor1_before.*` **1 failed** → `minor1_after.*` **1 passed**；P10c 形状现在汇总为 3/4，并明确 `business_assertion='partial'（期望 'success'）`，不再出现空错误。
- MINOR-2：`minor2.*` **2 passed**；真实 `wrong_customer_id` 分支与工具错误分支分别断言。
- MINOR-3：`minor3.*` **9 passed**；规格值 `success/required_evidence_matched/assertion`，未知值 `future_*` 在 API 与报告视图原样透传。
- MINOR-4：`openapi_copies.py` 生成 `openapi_manifest.json` 与 `openapi_md5.txt`：受管 **4** 副本 MD5 均为 `724f75dd4151b79c39a462e064b8e5e0`；磁盘其余同哈希 **2** 份亦逐份列明。旧 FA-05 证据 README/summary/md5 已同步订正。

## 最终回归数字

| 范围 | 结果 | 证据 |
|---|---|---|
| FA-05 聚焦 + OpenAPI 护栏 | **31 passed / 0 failed / 0 skipped**（19.16s） | `focused.log/.xml` |
| FA-01~04 套件 | **123 passed / 0 failed / 0 skipped**（31.63s） | `fa01_fa04.log/.xml` |
| 预置用例/报告 | **48 passed / 0 failed / 0 skipped**（32.42s） | `preset_cases.log/.xml` |
| 16 文件定向 | **229 passed / 0 failed / 0 skipped**（53.93s） | `targeted.log/.xml` |
| 全量 PG 矩阵（仅一次） | **2899 tests = 2891 passed + 8 skipped / 0 failed / 0 errors**（1403.07s） | `postgres_matrix.log/.xml` |

- `verify_evidence.py` 解析 JUnit 并与基线 XML 对账：新增 6 条、丢失 0 条；另 1 条为旧名更正，映射已记录。
- 8 个 skip 均为既有环境项：pg_dump/pg_restore 或 pg 客户端缺失、64 位平台无法复现符号位问题。
- 静态：9 个 Python 文件 `py_compile` 通过；`git diff --check 4dd239b..HEAD -- runtime tests` 通过。
- 凭据：`scan_secrets.py` 以 `secret/*.env` 中 4 个真实凭据形状值扫描新增代码、测试、证据及工程日志，**43 files / 0 hits**（`secret_scan.json`）。
- 所有 Provider/ERP 交互均为 loopback 替身；PG 为测试服务器隔离 schema；宿主机新增项目容器 0，真实外部连接 0。
- 未触碰 FA-06 事件流、FA-03/04 已闭环语义或 T06/T07/T08 核心判定链。

## 复跑

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/v14-fa05
PYTHONPATH=$PWD /opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  -m pytest -o addopts='' -q tests/test_fa05_reconciliation.py tests/test_fa05_runtime.py \
  tests/test_fa05_contract.py tests/test_openapi_contract_sync.py
```
