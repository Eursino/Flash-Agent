# 证据：CM-003 R1 审查修复（t_e26de060）

审查对象：`docs/code_review_report_cm003_r1.md`（approved=false：1 MAJOR + 9 MINOR + 8 INFO，security_issues=2）。
修复日志：`docs/fix_log_backend_cm003_cm006_20261124.md` §7（逐项对照 + 未修项与理由）。

| 文件 | 内容 | 怎么来的 |
|---|---|---|
| `new_cases.log` | 本卡新增/改动的效果用例全绿：`31 passed`（`test_cm003_r1_fixes.py` 13 例 + `test_db_schema.py` + `test_cm003_cm006_runtime_filters.py`） | 共享仓库工作区，`.venv/bin/python -m pytest <三文件> -o addopts="" -p no:cacheprovider -q` |
| `full_pytest.log` / `full_pytest.xml` | 全量回归 `2 failed, 967 passed, 1 skipped` | **隔离 worktree**（`git worktree add -b wt/t_e26de060_r1 … main`，HEAD `3cc48bc`）+ 本卡补丁，`PYTHONPATH=$PWD` 指向 worktree、用主仓 `.venv` 解释器；`-o addopts="" --junitxml=…` 取权威计数 |
| `contract_repro_without_patch.log` | 同一 worktree **stash 掉本卡全部改动**后跑 `tests/test_openapi_contract_sync.py`：仍然 `2 failed` | `git stash -u` → pytest → `git stash pop` |
| `query_plans.log` | m6 执行计划：`lower(tag)` 筛选在有/无 `0009` 表达式索引下的真实 `EXPLAIN QUERY PLAN`，以及 `status` 直接列比较 vs `lower(status)` | 一次性探针：临时 Alembic 库 + 200 台 × 5 标签 + `ANALYZE`；删索引后**新开连接**再看计划（SQLite 按连接缓存计划） |

## 全量回归的 2 个失败（与本卡无关，可复现）

| 失败用例 | 缺的 path | 归属 |
|---|---|---|
| `test_openapi_contract_sync.py::…[backend/docs/contracts/openapi.json]` | `/api/v1/runtimes/self/provider-secrets:resolve` | DEF-PV001-01 卡（`a951a0e`）加了路由未重导契约 |
| `test_openapi_contract_sync.py::…[/opt/data/projects/flash-agent/docs/contracts/openapi.json]` | 上述 + CM-003/006 四路径（94 vs 98 paths） | 原 CM-003 卡只同步了仓库副本，项目级副本未更新 |

本卡未改任何路由/查询参数/响应模型（`git diff` 只动 `fleet.py` 实现与测试/文档），因此不重新导出契约：
共享工作区里 `docs/contracts/openapi.json` 正被并行卡改写，重导出会互相覆盖。`contract_repro_without_patch.log`
证明这两个失败在**不含本卡改动**的干净 HEAD 上同样存在。
