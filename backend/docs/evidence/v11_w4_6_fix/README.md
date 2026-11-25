# v1.1 W4-6 R1 修复证据（MAJOR-1 + m-1/m-2/m-3）

- **任务卡**：`t_06a9c301` · `[v1.1][W4-6-fix] 退役 MAJOR-1 逃生通道 + 3 MINOR`
- **基线**：分支 `v1.1/w4-6` @ `80dbc00`（W4-6 退役主体 + 收尾）
- **本卡 commit**：`fd8ca18`（fix）+ 证据 commit（见 git log；未 push、未改 `main@ab559ab`）
- **上游报告**：`docs/code_review_report_v11_w4_6_r1.md` §3（MAJOR-1）/§10（m-1/m-2/m-3）
- **环境**：Python 3.13.5（后端 venv）+ PostgreSQL **16.16**（每用例独立 schema）；
  PG 凭据只经 `secret/pg.env` 注入环境变量，全部产物经口令扫描（见 §7）

## 0. 结论

| 项 | R1 | 本卡修复后 |
|---|---|---|
| MAJOR-1（G7 存量逃生通道不可达） | 真实 v1.0 库无法升到 head（唯一命令被改成 exit 2），dry-run 假绿灯 | **`--upgrade-source` 用冻结链升级源库副本**：v1.0 基线 25 表 → 36 表 head，原库 sha256/mtime 不变；GA 形态（0011）只补 0012–0014；两形态 migrate 后 verify **7/7** |
| m-1（dry-run 假绿灯） | 同源库 dry-run exit 0 / 正式迁移 exit 1 | dry-run 与正式迁移共用同一套 schema-gap 判定（空目标库按 `Base.metadata` 计划 schema），**两者 exit 1 且 gaps 完全相同** |
| m-2（配置报错回显带口令 URL） | `ValidationError.input_value` 回显原文 URL | `model_validator(mode="after")` + `ConfigValidationError(RuntimeError)`，异常文本只有方言级说明（5 条探针用例） |
| m-3（零调用点 `json_type_check`） | 契约/实现/门面/`__all__` 残留 | 删除（契约 + PG 实现 + 门面 + `__all__` + docstring 口径），唯一测试调用点改用生产 DDL 字面表达式 |
| runtime entrypoint | PG-only fail-closed | **不变**（`deploy/entrypoint-console.sh` 零改动；SQLite URL 仍 exit 2） |
| PG 全量矩阵 | 1398 passed / 1 skipped / 0 failed | **1407 passed / 2 skipped / 0 failed / 0 errors**（1409 collected，811.49s） |
| 凭据泄漏 | 0 | **0**（44 文件 / 503,989 B / 3 个真实口令值，0 命中） |

## 1. 修复项与落点

| 项 | 文件 | 关键点 |
|---|---|---|
| MAJOR-1 | `scripts/migrate_sqlite_to_pg.py`（`--upgrade-source` / `--upgrade-destination`、`frozen_*` / `upgrade_source_copy` / `_run_upgrade_source`）、`scripts/sqlite_upgrade/{manifest.json,ddl/*.sql,README.md}`、`docs/sqlite_legacy/v1_0_baseline.sql` | 只写副本；原库 sha256+mtime 前后比对；冻结链 head ≠ 代码 head → fail-closed；manifest 逐文件 sha256 + 语句数三重校验 |
| m-1 | `scripts/migrate_sqlite_to_pg.py`（`PlannedSchema`、`plan_tables` 目标表缺失 gap、dry-run gap_schema、目标 head 不匹配对 dry-run 同样生效） | dry-run 空目标库按 ORM 计划 schema 判定；非空目标库按真实内省（与正式一致） |
| m-2 | `console/config.py`（`ConfigValidationError`、`model_validator(mode="after")` 取代 `field_validator`） | 非 `ValueError` → pydantic 不包装，`input_value` 不再出现；env / kwargs 两条来源都覆盖 |
| m-3 | `console/db/dialect/contracts.py`、`console/db/dialect/postgres.py`、`console/db/json.py`、`tests/test_pg_profile.py` | 删除死代码；测试用 `jsonb_typeof(...)` 字面表达式（与迁移 DDL 同口径），CHECK 语义断言不变 |

### 1.1 `--upgrade-source` 为什么是「冻结链」而不是「再发一个脚本」

W4-6 把 0001–0014 改成只产出 PostgreSQL DDL，SQLite 分支在 `ab559ab`（退役前）之后消失。
本卡把该提交里 **14 个 revision 的 SQLite 分支逐条抓取**成数据文件（不是手写、不是重写迁移）：

| 项 | 值 |
|---|---|
| 冻结来源 | `v1.1/w4-6` 退役前 `ab559ab:console/migrations/versions/0001–0014` |
| 生成方式 | 临时目录对冻结链跑 `alembic upgrade`，用 `before_cursor_execute` 逐 revision 抓真实执行语句，过滤 `alembic_version` 记账语句 |
| 数据面 | `scripts/sqlite_upgrade/ddl/<revision>.sql`（`-- @@stmt` 分隔，触发器体里的 `;` 不受影响）+ `manifest.json`（revision/down_revision/sha256/语句数） |
| 语句总数 | 107（0001=41、0012=12、0004=7 … 0014=4；逐 revision 求和 = manifest 求和 = 107） |
| 基线归档 | `docs/sqlite_legacy/v1_0_baseline.sql`（v1.0.0 dev baseline，25 表，逐字节归档自项目 `docs/FlashAgent_Console_SQLite_schema_v1.sql`） |

`--upgrade-source` 行为：

1. `--source` 必须是 `sqlite:///` 且文件存在；先做只读体检（`integrity_check` / `foreign_key_check`）；
2. 复制成副本（默认 `<源库>.upgraded.db`；目标已存在 / 与源同文件 → exit 2，绝不覆盖）；
3. 读副本 `alembic_version`（无 → 从 0001 开始；`0011_canary_batches` → 只补 0012–0014；
   未知 revision → fail-closed），逐 revision **在副本上**执行冻结语句并 stamp `alembic_version`；
4. 升级后再次校验副本完整性，并核对**原库 sha256 + mtime 未变**（变了即 exit 1）；
5. 报告给出下一步命令（`--source <副本> --target ... --dry-run`）。

运行期完全不参与：`deploy/entrypoint-console.sh` 仍只接受 `postgresql`，`console/`、`runtime/`
零改动，`scripts/sqlite_upgrade/` 只被导入工具读取（数据文件，无 Python 模块）。

## 2. MAJOR-1 端到端演练（真实 v1.0 源库）

演练脚本（一次性，产物在 scratch）：`drill_w46fix_run.py`；结果 JSON：
`docs/evidence/v11_w4_6_fix/drill_summary.json`。

### 2.1 形态 A：v1.0 基线（25 表、无 `alembic_version`）

| 步骤 | 实测 |
|---|---|
| 源库 | `v1_0_baseline.db`：25 张 `fa_*` 表、`alembic_head=null`、integrity=ok、14 行业务数据 |
| `--upgrade-source` | exit 0；应用 **14/14** revision（语句数 41+3+9+7+5+4+4+3+2+4+5+12+4+4）；副本 36 表、head=`0014_backup_metadata`、`user_version=14` |
| 原库不变 | sha256 相同、mtime 相同、仍 25 表、仍无 `alembic_version` |
| 迁移 / 校验 | `--dry-run` exit 0（36 表 / 14 行）；正式 `--fresh` exit 0，**verify 7/7**（`row_counts`/`content_fingerprint`/`pk_set_hash`/`secret_ciphertext`/`alembic_head`/`foreign_keys`/`business_invariants` 全 true） |

### 2.2 形态 C：v1.0.0-GA 形状（head `0011_canary_batches`，30 表）

| 步骤 | 实测 |
|---|---|
| 源库 | 归档基线 + 冻结链 0001→0011；30 张 `fa_*` 表、`alembic_head=0011_canary_batches` |
| `--upgrade-source` | exit 0；只应用 **0012/0013/0014**（12+4+4 语句）；副本 36 表、head=`0014` |
| 原库不变 | sha256/mtime 相同、仍 30 表、仍停在 `0011_canary_batches` |
| 迁移 / 校验 | `--dry-run` exit 0（36 表）；正式迁移 exit 0，**verify 7/7** |

### 2.3 冻结链语义正确性（不只是"能跑通"）

副本升级后抽样核对迁移内回填/默认值（`test_upgrade_source_upgrades_real_v1_0_copy_then_migrates_green`）：

| 断言 | 值 |
|---|---|
| 0005 回填：`fa_profile_artifacts.status` | `published`（历史行「最新即生效」语义保留） |
| 0010 默认值：`fa_runtimes.health_components_json` | `{}` |
| 0010 默认值：`fa_config_assignments.apply_attempts` | `0` |
| 存量行数 | `fa_users` 1 行（未丢数据） |

## 3. m-1：dry-run 与正式迁移同一套 schema-gap 判定

修复前：`--dry-run` 走 `plan_tables(source, None)`（跳过 gap 判定）→ 对"v1.0 schema + 手工 stamp
到 head"的源库报 `[PASS] dry-run`，同源库正式迁移 exit 1。

修复后（`test_dry_run_schema_gap_matches_formal_migrate`，R1 形态 B 复现）：

| 命令 | 修复前 | 修复后 |
|---|---|---|
| `--dry-run`（空目标库） | exit 0（假绿灯） | **exit 1**，`preflight.schema_gaps` 含 `fa_config_versions` / `fa_runtimes` / `fa_profile_artifacts` |
| 正式 `--fresh` | exit 1 | exit 1，**gaps 列表与 dry-run 逐项相同** |

实现要点：空目标库时按 `PlannedSchema`（`Base.metadata` = Alembic head 期望结构；由
`test_migration_dialects::test_pg_fresh_install_roundtrip` 保证迁移产物与 ORM 一致）判定；
非空目标库仍走真实内省；目标库 head 与代码 head 不匹配在 **dry-run 同样失败**；
源库表在目标 schema 中不存在 → 显式 gap（此前是下游 INSERT 报错）。

## 4. m-2：配置校验异常不回显带口令 URL

`tests/test_config_url_validation.py`（5 passed）：

| 用例 | 断言 |
|---|---|
| `mysql://fa_user:<fake-secret>@db.example:3306/...`（env 来源） | 抛 `ConfigValidationError`；异常文本 **不含** 口令 / `input_value`；含 `不支持的数据库方言` 与 `'mysql'`（scheme 保留排障） |
| 无法解析 URL（env 来源） | 文本只有「FA_DATABASE_URL 无法解析为合法 URL（内容不回显）」 |
| `Settings(database_url=...)`（kwargs 来源） | 同样脱敏 |
| `sqlite:////data/flash_agent_console.db` | 仍 fail-closed（"SQLite 已退役" + 指向 `--upgrade-source`），不回显库路径 |
| 合法 PG URL / 空串 | 正常通过（首尾空白裁剪） |

机制：`model_validator(mode="after")` 抛 `ConfigValidationError(RuntimeError)`（非 `ValueError`），
pydantic 不包装 → 不会有 `input_value`；`mode="after"` 同时覆盖环境变量来源（`field_validator`
+ `ValueError` 的旧路径会把 `input_value='mysql://user:…'` 打进异常）。

## 5. m-3：`json_type_check` 删除

`grep -rn json_type_check console/ runtime/ scripts/` → 删除后 **0 处**（此前只有定义 + `__all__`
+ 一个测试调用点）。测试改为 `CheckConstraint("jsonb_typeof(body) = 'object'")` /
`("jsonb_typeof(items) IN ('object','array')")`，与迁移 DDL / `docs/schema_postgres_v1.1.sql` 同口径；
`tests/test_pg_profile.py` 的 CHECK 拒绝非法形状断言保持（165 passed 中的相关用例）。

## 6. 门禁与 PG 矩阵

### 6.1 静态耦合审计（与 R1 同口径）

```
$ python scripts/audit/audit_sqlite_coupling.py --max-product-blocking 10 --max-business-adapter 0
[audit] OK product_blocking=10 <= 10
[audit] OK business_adapter=0 <= 0
```

冻结链是 **`.sql` 数据文件 + `manifest.json`**（审计只扫 `*.py`），因此不改变收敛指标；
`--upgrade-source` 的驱动复用工具内既有 SQLAlchemy 引擎（未新增 `import sqlite3` / `PRAGMA` 可执行字面量）。

### 6.2 PG 全量矩阵

命令（`scripts/test_matrix.sh postgres`，客户端工具走 `docs/evidence/v11_w3_4/scripts/shim/`）：

```
FA_SECRET_DIR=/opt/data/projects/flash-agent/secret \
FA_PG_DUMP_BIN=…/backend/flash-agent-backend/docs/evidence/v11_w3_4/scripts/shim/pg_dump \
FA_PG_RESTORE_BIN=…/backend/flash-agent-backend/docs/evidence/v11_w3_4/scripts/shim/pg_restore \
PYTHON=…/.venv/bin/python JUNIT_DIR=<scratch> bash scripts/test_matrix.sh postgres -q -p no:cacheprovider
```

| 指标 | 实测（JUnit `w46fix_junit2/postgres_matrix.xml`） |
|---|---|
| collected | **1409**（R1 1399 + 本卡新增 10 用例） |
| passed | **1407** |
| skipped | **2** |
| failed / errors | **0 / 0**（`<failure`/`<error` 标签计数 0） |
| 耗时 | **811.49s（13m31s）** |

2 条 skip 均为环境性，与改动无关：

| skip | 原因 |
|---|---|
| `test_fs_guard.py::test_f_type_read_is_unsigned` | 64 位平台 `c_long`/`c_ulong` 读数一致（R1 同一条） |
| `test_openapi_contract_sync.py::…[<仓外 openapi 副本>]` | 参数化的**仓外**副本路径 `…/cache/docs/contracts/openapi.json` 不存在；仓库内副本实跑并通过（本卡未改路由，契约文件无需重生成） |

> 首跑（20:16，`pg_matrix_w46fix.log`）为 1401 passed / 8 skipped / 0 failed（772.43s）：其中 7 条
> skip 是本机把 `FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN` 指到了**项目目录下不存在的** shim 路径
> （`docs/evidence/v11_w3_4/scripts/shim/` 实际在 backend 仓内），属调用参数错误；改为正确路径后
> 复跑即上表。两轮 **0 failed** 结论一致。

## 7. 凭据扫描

| 指标 | 实测 |
|---|---|
| 扫描范围 | 本卡改动文件 + `scripts/sqlite_upgrade/**` + 证据 + 演练报告 JSON + 矩阵日志 |
| 文件数 / 字节 | **44 / 503,989**（含本证据目录与矩阵日志；结果文件 `leak_scan_w46fix.json`） |
| 真实口令值（`secret/pg.env` 的 3 个 `*_PASSWORD`） | **0 命中** |
| 模式命中（`pg_url_with_creds` 11 + `password_kw` 3） | 12 处为**测试假凭据**（脱敏用例固定串）、1 处工具 docstring 占位符 `user:pass@host`、1 处 README 环境变量占位 `${PG_OWNER_USER}:${PG_OWNER_PASSWORD}` |
| 演练报告 `target_url` | 工具自身脱敏：`postgresql+psycopg://192.168.112.55:5432/flashagent?…`（userinfo 已抹） |

## 8. 工程日志（UTC）

| 时间 | 动作 | 结果 |
|---|---|---|
| 20:06 | 读卡 + R1 报告 §3/§10，定位 `w4-6` worktree @80dbc00 | 修复面确认 |
| 20:08 | 从 `ab559ab` 抽取冻结迁移链 → `scripts/sqlite_upgrade/ddl/*.sql`（107 语句）+ manifest | 逐 revision 抓语句 |
| 20:10 | 实现 `--upgrade-source` + `PlannedSchema`（m-1）+ `ConfigValidationError`（m-2）+ 删 `json_type_check`（m-3） | 代码落地 |
| 20:11 | 追加 10 个用例（upgrade-source 3 + 选项/组合 2 + dry-run 对称 1 + 脱敏 5 参数化 → 实收 10） | — |
| 20:12 | 目标用例首跑：`test_migrate_sqlite_to_pg` 暴露冻结链首条语句被分隔符逻辑吞掉（0002 索引找不到表）→ 修 splitter + manifest 语句数校验 | 13 passed |
| 20:13 | `test_config_url_validation` + 5 个关联套件 | 5 passed；165 passed/1 skipped |
| 20:14 | 审计门禁 | product_blocking=10 / business_adapter=0，exit 0 |
| 20:15 | 检查点 commit `fd8ca18`（只 add 本卡路径） | — |
| 20:16 | PG 全量矩阵（首跑） | 1401 passed / 8 skipped / **0 failed**（772.43s）；8 skip 中 7 条为 shim 路径写错导致客户端工具不可用（环境性） |
| 20:30 | 演练形态 A/C（真实 v1.0 / GA 0011）→ upgrade-source → dry-run → migrate | 两形态 verify **7/7** |
| 20:32 | 凭据扫描 | 真实口令 0 命中 |
| 20:33 | 以正确 shim 路径**复跑** PG 全量矩阵 | **1407 passed / 2 skipped / 0 failed / 0 errors**（1409 collected，811.49s；skip 为 64 位平台 + 仓外 openapi 副本） |

**预算**：卡上限 7200s；本卡实际约 35 分钟（含两轮 13 分钟矩阵）。
**纪律**：只 add 本卡路径（`git add --` 显式清单）；未 push、未改 `main`；PG 凭据只经环境变量注入子进程。
