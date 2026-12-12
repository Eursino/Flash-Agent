# 后端工程日志 — v1.1.1 FIX-BE-D1b（D1 方向修正：列表默认不展示已注销 Runtime）

- 卡：`t_78928633`｜分支 `v1.1.1/fix-be`｜基线 `ce42a1b`｜未 push、`main` 未动、前端未触碰
- 需求：`docs/requirements_v1.1.1.md` D1（人类反馈：新注册 Runtime 无法删除、状态恒显示已注销）
- 人类裁决：软注销（`DELETE`→`status=revoked`）保留；**列表不应继续展示已注销**；
  核心修复 = 列表过滤，而不是物理删除

## 1. 根因

`console/api/routes/fleet.py::list_runtimes` 的查询链只有「可见范围 + 各维度筛选」，
**没有状态终态过滤**：`DELETE /runtimes/{id}` 写入的 `status='revoked'` 与
`pending/online/offline` 一样进列表、进 `total`、进关键词检索。前序卡（`t_d24c703d`）
补的 `POST /runtimes/{id}:purge` 只解决「想彻底清走」的管理场景，没有解决「默认列表
一堆已注销死机器」的展示问题 —— 本条按裁决改用过滤修。

## 2. 改动

| 文件 | 改动 |
|---|---|
| `console/api/routes/fleet.py` | `list_runtimes` 新增 `include_revoked: bool = Query(False, …)`；默认 `Runtime.status != 'revoked'`（SQL 层，`count()` 之前）；显式 `?status=revoked` 视为查看意图不做排除；docstring 写明软删除默认不可见的口径 |
| `tests/test_v111_d1b_list_excludes_revoked.py`（新增） | 6 条证伪用例：默认排除（且详情/DB 行仍在）、`include_revoked=true` 可见、非法布尔值 400、`total`/分页同口径、显式 `status=revoked` + 多值 OR、非 revoked 状态照常展示、`:purge` 后 `include_revoked` 也不复活；文件内 `control_enabled=False`（控制面 tick 会改写状态，见 §4） |
| `tests/test_cm003_cm006_runtime_filters.py` | 50 台数据集有意含 10 台 `revoked`，全量/排序/分页/关键词断言改走新增 helper `get_including_revoked()`（显式 `include_revoked=true`），被测算的仍是筛选/排序/分页效果；默认可见性由新文件覆盖 |
| `docs/contracts/openapi.json` + 项目级 `docs/contracts/openapi.json` | `scripts/export_openapi.py` 重导出（109 paths，diff 仅 `include_revoked` 参数与列表 docstring） |

语义边界（明确不做的）：
- `DELETE` 的软注销语义**不变**（行保留、凭证/注册令牌撤销、审计可追溯）；
- `POST /runtimes/{id}:purge` 物理删除端点**保留**（前序卡资产，非 D1 核心），与过滤无冲突；
- 不做数据库物理删除迁移，不动历史 revoked 行；
- `GET /runtime-filter-options` 的状态词表仍含 `revoked`（下拉里选它 = 显式 `status=revoked`，
  能正常查到已注销机器，管理侧可用）。

## 3. 验证（全部亲跑，证据见 `docs/evidence/v111_fix_be_d1b/`）

- **证伪 A/B**：同一份新用例在基线 `ce42a1b` = **3 failed / 3 passed**；
  修复 HEAD = **6 passed**。基线三条红分别是「revoked 仍在默认列表」「`include_revoked`
  未声明被静默忽略（200 而非 400）」「`total` 把 revoked 计入（4 vs 3）」。
- **定向复验**：新文件 + `test_cm003_cm006_runtime_filters.py` + 契约同步 = **12 passed / 34.49s**。
- **PG 全量矩阵**（`scripts/test_matrix.sh postgres`）两轮：
  第 1 轮 1497 passed / 8 skipped / 1 failed（954.01s，红 = 本卡新用例的控制面 tick 竞争，
  已修）；第 2 轮 1497 passed / 8 skipped / 1 failed（923.90s，红 = `test_def017`
  并发用例 `DeadlockDetected` 抖动，隔离复跑单用例 1 passed/6.13s、整文件 5 passed/7.30s）。
  本卡新增 6 条在矩阵里 6/6 绿。
- **契约**：`test_openapi_contract_sync` 两副本 2 passed。
- **凭据 0**：3 个 PG 口令真值扫证据/代码/契约 → `password_hits=NONE`（`leak_check.log`）。

## 4. 踩坑记录（给后续同类卡）

1. **列表过滤类改动会撞「数据集里故意造 revoked」的既有回归**：`test_cm003_cm006_runtime_filters.py`
   的 50 台数据集把 `revoked` 当作 5 种状态之一。正确做法是让该用例显式
   `include_revoked=true`（它测的是筛选/排序/分页），而不是放宽产品语义。
2. **断言「状态分布」的用例必须关控制面**：TestClient 里没有真实控制连接，控制面 tick 会把
   Runtime 一律置 `offline`；单跑常绿、全量矩阵必红（实测 `online→offline` 翻转）。
   `test_cm003_cm006_runtime_filters.py` 已有同款 `settings` 覆盖，新文件照抄即可。
3. **全量矩阵里 `test_def017_*` 的 `DeadlockDetected` 是既有抖动**：隔离复跑绿即可归因，
   记得把「failed 集合两轮不同」写进证据（比只报 0 failed 更诚实）。
4. 项目统一把参数校验失败映射成 **400 `VALIDATION_ERROR`**（不是 FastAPI 默认 422），
   断言布尔参数非法值时要按 400 + `details.fields[].loc` 写。

## 5. 提交

- `0959ec4` fix(console): D1 列表默认排除已注销 Runtime + include_revoked 审计口子
  （代码 + 用例 + 契约）
- 证据包与本日志：见本分支下一提交（`docs/evidence/v111_fix_be_d1b/` + 本文件）

## 6. 遗留 / 未做（明确越界项）

- 前端列表状态展示与「删除入口」属 D1 前端侧（本卡禁触碰前端），需前端卡按
  `include_revoked` 默认 false 的口径核对列表与筛选下拉；
- `GET /runtime-groups/{id}` 成员列表、`/runtime-filter-options` 的词表/计数未纳入本次过滤语义
  （裁决只要求 Runtime 列表），若后续要求一致收敛，另开卡。
