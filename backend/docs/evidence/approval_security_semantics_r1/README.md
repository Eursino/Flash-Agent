# 审批安全语义 B1 + 2 MAJOR 证据（t_fddd94d8 / 接力卡 t_d9880af5）

修复说明见 `docs/fix_log_backend_approval_security_semantics_20261124.md`。

## 环境与命令

- 干净隔离 worktree：`wt-t_d9880af5`（`git worktree add main`，HEAD `fb78fb8`），
  本卡改动以 `git diff f39a4a3`（前序 WIP worktree `wt-t_fddd94d8`）为 patch 三方应用，
  **10 个跟踪文件全部 "Applied cleanly"**，另新增 2 个文件（新用例 + 修复日志）。
- 解释器：主仓 `.venv/bin/python` + `PYTHONPATH=<worktree>`（worktree 内无 `.venv`）。
- 全量：`python -m pytest -o addopts="" -p no:cacheprovider tests/ --junitxml=<file> -q`
  （`pyproject` 的 `addopts` 已含 `-q`，附加 `-q` 会变 `-qq` 吞掉计数行，故显式清空）。
- 基线对照：`wt-t_d9880af5-base`（同一 `main` HEAD `fb78fb8`，**不打本卡 patch**，同一命令）。

## 结果

| 运行 | 树 | 用例数 | passed | skipped | failed |
| --- | --- | --- | --- | --- | --- |
| 本卡 | main `fb78fb8` + patch | 975 | 972 | 2 | 1（`test_openapi_contract_sync`，**基线同款**） |
| 基线 | main `fb78fb8`（无 patch） | 970 | 966 | 2 | 2（`test_openapi_contract_sync` + `test_preset_case_executes_for_real[tool_timeout]` 抖动） |

- 新增用例 5 例（`tests/test_approval_security_semantics.py`），故 `975 - 970 = +5`。
- **失败集合基线 ⊇ 本卡**：本卡没有引入任何新失败。
- `test_preset_case_executes_for_real[tool_timeout]` 为**时间抖动**：基线全量里失败，
  本卡全量与基线定点复跑均通过（见 `contract_and_cases_repro_without_patch.log`：
  该文件里只有契约一条红）。

### 唯一红灯归因（跨卡继承，非本卡）

`tests/test_openapi_contract_sync.py::test_contract_matches_live_app_spec`：
不依赖本卡 patch 即可复现（见 `contract_and_cases_repro_without_patch.log`）。
app spec 多出 `/api/v1/runtimes/self/provider-secrets:resolve` —— 该路由由 `main` 上的
`a951a0e`（DEF-PV001-01，**别的卡**）加入 Console，而 `docs/contracts/openapi.json`
最后一次同步是 `5c079ee`（CM-003），未重导出。本卡未改任何 Console 路由。
另：该文件此刻在共享工作区被其他 worker 并发重写（hotspot），故本卡**不**代其重导出，
避免撞车；修法为在加了该路由的卡上执行
`scripts/export_openapi.py --output docs/contracts/openapi.json`。

## 定向回归（`targeted_pytest.log`，74 passed）

```
tests/test_approval_security_semantics.py   5
tests/test_audit_tool_chain_approval.py    13
tests/test_fr012_no_duplicate_write.py      5   # FR-012 夹具未被审批范围门控误伤
tests/test_wecom_runtime_wiring.py         39
tests/test_def015_approval_control_api.py  12
```

## 文件

- `full_pytest.log` / `full_pytest.xml`：本卡全量（真实输出，含失败 trace）。
- `baseline_full_pytest.log` / `baseline_full_pytest.xml`：基线全量。
- `targeted_pytest.log`：定向回归（`-v`，逐例可见）。
- `contract_and_cases_repro_without_patch.log`：基线定点复跑（证契约红灯与本卡无关、
  `tool_timeout` 为抖动）。
