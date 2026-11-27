# v1.1.1 FIX-BE-D1b 证据包：Runtime 列表默认排除已注销（软删除终态）

- 卡：`t_78928633` —[v1.1.1][FIX-BE-D1b] D1 方向修正：Runtime 列表默认不展示已注销
- 分支：`v1.1.1/fix-be`，基线 `ce42a1b`（前序卡 3 提交之上叠加），本卡提交见 `git log`
- 改动面：`console/api/routes/fleet.py`（列表过滤 + `include_revoked` 参数）、
  `tests/test_v111_d1b_list_excludes_revoked.py`（新增 6 条）、
  `tests/test_cm003_cm006_runtime_filters.py`（显式 include_revoked 适配）、
  `docs/contracts/openapi.json`（+项目级 `docs/contracts/openapi.json` 同源重导出）
- 未 push、`main` 未动、前端未触碰。

## 1. 人类裁决与根因定位

人类裁决：D1 的**软注销可以保留**（`DELETE /runtimes/{id}` → `status='revoked'` + 撤销
凭证/注册令牌），但**列表不应继续展示已注销 Runtime**。核心修复 = 列表过滤，不是物理删除。

基线缺陷点（`console/api/routes/fleet.py::list_runtimes`，ce42a1b）：查询只按
`visible_runtime_ids` / `status` / `node_id` / `group_id` / `tag` / `version` / `model` /
`keyword` 过滤，**没有任何状态下线过滤** —— 软注销的行与其 `total` 一视同仁地进列表，
于是客户端首页永远挂着「已注销」的死机器，且关键词/详情都能搜到。

## 2. 修法

```python
if not include_revoked and "revoked" not in statuses:
    query = query.filter(Runtime.status != "revoked")
```

- 默认（`include_revoked=false`）排除 `revoked`，`total` / 分页同口径（在 `count()` 之前）；
- `?include_revoked=true` = 管理审计入口，revoked 与其它状态一起返回；非法布尔值走既有
  参数校验 400 `VALIDATION_ERROR`（不会静默当 true）；
- 显式 `?status=revoked`（含多值 OR 里带 revoked）仍然可见 —— 筛选即查看意图，既有的
  审计/清理用法（`test_cm003_cm006_runtime_filters.py` 的用后清理断言）不被破坏；
- `pending/online/degraded/offline` 不受影响；
- `DELETE` 软注销语义不变；前序卡的 `POST /runtimes/{id}:purge` 物理删除端点保持原样，
  与列表过滤无冲突（purge 后即使 `include_revoked=true` 也不会「复活」行，有用例钉住）。

## 3. 证伪 A/B（同一份用例，基线红 → 修复绿）

| 运行 | 命令 | 结果 |
|---|---|---|
| 基线 `ce42a1b`（detached worktree） | `pytest tests/test_v111_d1b_list_excludes_revoked.py` | **3 failed / 3 passed**（`baseline_ce42a1b.log` / `.xml`） |
| 修复 HEAD | 同上 | **6 passed**（`fix_head.log` / `.xml`） |

基线三条红的实际断言（摘自 `baseline_ce42a1b.log`）：

1. `test_list_excludes_revoked_by_default` — `AssertionError: 软注销的 Runtime 仍出现在默认列表：[…, …]`
   （两台都被返回，其中一台 `status=revoked`）；关键词精确搜已注销 id 也能命中。
2. `test_include_revoked_true_returns_revoked_alongside_others` — `assert 200 == 400`：
   基线根本不认识 `include_revoked`，非法值被静默忽略（参数未声明）。
3. `test_revoked_rows_not_counted_in_total` — `assert 4 == 3`：`total` 把 revoked 计入，
   翻页末页会多出死行。

## 4. 契约

`GET /api/v1/runtimes` 新增 query 参数 `include_revoked`（`boolean`，`default: false`），
`docs/contracts/openapi.json` 与项目级 `docs/contracts/openapi.json` 由
`scripts/export_openapi.py` 一次重导出（109 paths，diff 仅该参数 + 描述）；
`tests/test_openapi_contract_sync.py` 两副本 2 passed。

## 5. 定向复验（HEAD）

`pytest tests/test_v111_d1b_list_excludes_revoked.py tests/test_cm003_cm006_runtime_filters.py
tests/test_openapi_contract_sync.py` → **12 passed / 34.49s**（`targeted_regression.log`）。

## 6. PG 全量矩阵（`scripts/test_matrix.sh postgres`）

| 轮次 | 结果 | 归因 |
|---|---|---|
| 第 1 轮 | 1 failed / 1497 passed / 8 skipped（954.01s） | `test_non_revoked_statuses_all_still_listed`：控制面 tick 把 `online` 翻成 `offline`（TestClient 无真实控制连接）。**本卡新用例的测试卫生问题**，已按 `test_cm003_cm006_runtime_filters.py` 同款做法在文件内关掉控制面（`control_enabled=False`），断言面不变 —— 见 `pg_matrix_first_run.log` |
| 第 2 轮 | 1 failed / 1497 passed / 8 skipped（923.90s） | `test_def017_effective_first_hit_race.py::test_concurrent_first_hit_http_mixed_effective_and_diff`：`psycopg.errors.DeadlockDetected`（并发首命中竞态用例的既有抖动，与本卡改动无交集）。**隔离复跑**：单用例 `1 passed/6.13s`、整文件 `5 passed/7.30s` —— `def017_rerun.log` / `def017_file_rerun.log` |

本卡新增用例在第 2 轮全量里 6/6 全绿（`tests/test_v111_d1b_list_excludes_revoked.py ......`，
矩阵日志第 121 行）。两轮各 1497 passed、8 skipped 的口径一致；failed 集合两轮互不相同，
说明不是本卡改动引入的系统性红。

## 7. 凭据 0

`leak_check.log`：对 `docs/evidence/v111_fix_be_d1b/**`、本卡工程日志、新增用例、契约文件
用 `secret/pg.env` 的 3 个口令真值扫描 → `scanned_files=19 password_values=3 password_hits=NONE`
（只打印 文件:行号，不打印值）。

## 8. 复跑命令

```bash
cd backend/flash-agent-backend
set -a && . ../../secret/pg.env && set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
export FA_TEST_DB_DIALECT=postgres
.venv/bin/python -m pytest -o addopts="" tests/test_v111_d1b_list_excludes_revoked.py
PYTHON=$PWD/.venv/bin/python scripts/test_matrix.sh postgres          # PG 全量（~15.4min）
```

基线红（证伪）复跑：`git worktree add /tmp/d1b_base ce42a1b --detach`，把新增用例拷进
`tests/`，用主仓解释器 + `PYTHONPATH=$PWD` 跑同一文件。
