# 修复日志 · v1.1 W4-6 R1（MAJOR-1 G7 逃生通道 + m-1/m-2/m-3）

- **卡片**：`t_06a9c301` `[v1.1][W4-6-fix] 退役 MAJOR-1 逃生通道 + 3 MINOR`
- **分支 / 基线**：`v1.1/w4-6` @ `80dbc00`
- **commit**：`fd8ca18`（代码 + 冻结链 + 用例）+ 证据 commit（`docs/evidence/v11_w4_6_fix/`、本日志；见 `git log --oneline v1.1/w4-6`）
- **上游报告**：`docs/code_review_report_v11_w4_6_r1.md`（§3 MAJOR-1、§10 m-1/m-2/m-3）
- **纪律**：未 push、未改 `main@ab559ab`；只 `git add --` 本卡路径；PG 凭据只经 `secret/pg.env` → 环境变量

## 1. 改了什么

### MAJOR-1（G7「退役但存量可迁」）

`scripts/migrate_sqlite_to_pg.py` 新增离线模式 `--upgrade-source` / `--upgrade-destination`：

- 用**冻结的 v1.0→0014 SQLite 迁移链**（`scripts/sqlite_upgrade/ddl/*.sql` + `manifest.json`，
  逐条抓自退役前提交 `ab559ab` 的 14 个 revision，共 107 条语句）升级**源库副本**：
  默认输出 `<源库>.upgraded.db`，目标已存在 / 与源同文件一律 exit 2（绝不覆盖）；
- 原库全程只读：复制后校验副本 sha256 与原库一致；升级结束再校验原库 sha256 + mtime 未变，
  任一变化即 exit 1（"只允许写副本"是硬约束，不是约定）；
- 按副本 `alembic_version` 决定从哪开始（无 → 0001；`0011_canary_batches` → 0012–0014；
  未知 → fail-closed），每条 revision 在单事务内执行并 stamp `alembic_version`；
- 冻结链 head ≠ 代码 head → fail-closed；manifest 逐文件 sha256 + 语句数不符 → fail-closed；
- preflight 的 `source_head_matches_code` hint 改为 `--upgrade-source`（原 hint 指向已死的
  `migrate_and_bootstrap.py --database-url sqlite:///…`，R1 MAJOR-1 第 2 点）；
- `docs/evidence/v11_w4_1/README.md` §边界第 3 条同步更新（不再指向死命令）。

**运行期不变**：`deploy/entrypoint-console.sh`、`console/`、`runtime/` 零改动，SQLite URL 仍
exit 2；冻结链只是数据文件（无 Python 模块），只被导入工具读取。

### m-1（dry-run 假绿灯）

- 新增 `PlannedSchema`（`Base.metadata`）：空目标库的 dry-run 用**计划 schema**做与正式迁移
  完全相同的列 gap 判定（正式迁移先 `alembic upgrade head` 再内省，得到的就是这份 schema）；
- 目标库 head 与代码 head 不匹配时，dry-run 同样失败（此前只有正式迁移失败）；
- 源库表在目标 schema 中不存在 → 显式 gap（此前是下游 INSERT 才炸）。

### m-2（配置校验回显带口令 URL）

- `console/config.py`：`field_validator` + `ValueError`（会被 pydantic 包成 `ValidationError`，
  文本带 `input_value='mysql://user:…'`）改为 `model_validator(mode="after")` +
  `ConfigValidationError(RuntimeError)`：非 `ValueError` 不被 pydantic 包装，异常文本只有
  方言级说明（scheme 保留，便于排障）；`mode="after"` 同时覆盖环境变量来源。

### m-3（零调用点 `json_type_check`）

- 删除 `console/db/dialect/contracts.py` 契约方法、`postgres.py` 实现、`console/db/json.py`
  门面 + `__all__` 条目 + docstring 口径；`tests/test_pg_profile.py` 唯一调用点改用生产 DDL
  字面表达式（`jsonb_typeof(...)`），CHECK 语义断言保持。

## 2. 验证（全部亲跑）

| 项 | 命令 / 用例 | 结果 |
|---|---|---|
| 端到端（MAJOR-1） | 真实 v1.0 基线（25 表）→ `--upgrade-source`（14 revision）→ dry-run → `--fresh` migrate | verify **7/7**；原库 sha256/mtime 不变、仍 25 表 |
| 端到端（GA 形态） | v1.0.0-GA 形状（`0011`，30 表）→ `--upgrade-source`（只补 0012–0014）→ migrate | verify **7/7**；原库仍停 `0011` |
| upgrade-source 用例 | `tests/test_migrate_sqlite_to_pg.py`（5 个新用例，含选项组合/拒绝覆盖） | 13 passed |
| m-1 对称 | `test_dry_run_schema_gap_matches_formal_migrate` | dry-run 与正式迁移都 exit 1 且 gaps 逐项相同 |
| m-2 脱敏 | `tests/test_config_url_validation.py`（5 用例：env/kwargs/不可解析/sqlite/合法） | 5 passed，`input_value` 与口令均不出现 |
| 关联套件 | `test_pg_profile` / `test_pg_only_runtime` / `test_migration_dialects` / `test_entrypoint_shell` / `test_fs_guard` | 165 passed / 1 skipped |
| 静态耦合审计 | `--max-product-blocking 10 --max-business-adapter 0` | exit 0（10 / 0，与 R1 同口径） |
| PG 全量矩阵 | `scripts/test_matrix.sh postgres`（客户端工具走 w3_4 shim） | **1409 collected / 1407 passed / 2 skipped / 0 failed / 0 errors**（811.49s；skip = 64 位平台 + 仓外 openapi 副本） |
| 凭据扫描 | 44 文件 / 503,989 B / 3 个真实口令值 | **0 命中** |

## 3. 回归风险与边界

- 冻结链是**数据**（`.sql` + manifest），不进运行期；`console/migrations` 仍是唯一 PG DDL 事实源。
- `--upgrade-source` 不迁移数据、不连目标库；正式迁移的 preflight 仍要求源库已在 head。
- 新增 revision 时必须同步冻结链（否则 `--upgrade-source` 因 head 不一致 fail-closed）；
  生成方式写在 `scripts/sqlite_upgrade/README.md`。
- `ConfigValidationError` 取代了 URL 校验的 `ValidationError`：仓库内无调用方依赖旧异常类型；
  启动期行为仍是 fail-closed（异常更干净，文本不含凭据）。
- 部署层残留（compose/Dockerfile 的 SQLite 默认值）仍属 W4-3，本卡不改变其登记状态。
