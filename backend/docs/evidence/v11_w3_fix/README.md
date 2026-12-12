# v1.1 W3-fix-R1 证据包（B-1 + M-1 + 4 MINOR）

- **卡片**：kanban `t_fe8d5ea4`（[v1.1][W3-fix-R1] PG 审查修复）— backend_dev
- **分支**：`v1.1/w3`，基线 `036dbb8`（W3-5c 收尾）；修复 commit `dee96e5`（实现）+ `06f3a7c`（用例措辞）
- **前序审查**：`docs/code_review_report_v11_w3_r1.md`（approved=false：1 BLOCKER + 1 MAJOR + 4 MINOR）
- **纪律**：未 push、未改 main；凭据只在进程内组装，本目录全部产物**不含口令字面量**（扫 0 命中）
- **复现方式**：`probes/` 下每个探针都可对 baseline（036dbb8 独立 worktree）与 fix 树各跑一次，
  `PROBE_TREE=<tree> PROBE_LABEL=baseline|fix PYTHONPATH=<tree> <venv>/python probes/<probe>.py`

## 1. BLOCKER B-1：启动日志泄漏 PG 明文口令

| 项 | baseline @036dbb8 | fix @dee96e5 |
|---|---|---|
| 启动日志行（脱敏后存档） | `db=postgresql+psycopg://***PG_OWNER_USER***:***REDACTED-PG_OWNER_PASSWORD***@192.168.112.55:5432/flashagent?sslmode=disable&options=…` | `db=postgresql+psycopg://192.168.112.55:5432/flashagent?…` |
| 口令命中 | **leaked=True**（1 处，行内偏移 72 / 长 28） | **leaked=False**（0 处） |
| userinfo 是否出现 | 是（`@` 存在） | 否 |
| 查询串（`sslmode`/`options`） | 原样出现 | 折成 `…` |
| 证据 | `b1_startup_log_baseline.json` | `b1_startup_log_fix.json` |

修复：`console/main.py` 启动日志改走 `shared.protocols.urls.redact_url`（与 PG profile/审计出口同口径）。
**同源第二处**（本卡发现）：`console/db/fsguard.py::_describe_url` 原样回显 `FA_DATABASE_URL`，而
`deploy/entrypoint-console.sh:14` 直接把它传给 fsguard CLI → 一并改为 `redact_url`。
实测（假凭据 URL）：`[fsguard] 校验 URL=postgresql+psycopg://pg.example:5432/flashagent?…`（无 userinfo）。

用例：`tests/test_pg_error_mapping.py::test_startup_log_uses_redacted_dsn`（两条矩阵都跑；PG 矩阵
用真实带口令 DSN 断言 0 命中 + 无 `@` + 无 `sslmode`）。

## 2. MAJOR M-1：API 层错误映射接入（map_db_error / run_with_retry 不再是死代码）

新增 `console/db/errors.py::classify(exc) -> DbErrorKind`：按**异常自身**解包驱动族
（`exc.orig` → sqlite3 / psycopg），交给对应方言 profile 的 `map_db_error`，不复制 SQLSTATE 表。
`console/api/errors.py::_database_error_response` 统一消费：

| SQLSTATE | 分类 | HTTP（fix） | HTTP（baseline） |
|---|---|---|---|
| 53100 / 53200 | `disk_full` | **507 STORAGE_FULL** | 500 |
| 53300 | `busy` | **503 DB_BUSY** + Retry-After 1 | 500 |
| 57014（服务端真实产生） | `busy` | **503 DB_BUSY** | 500 |
| 57P03 | `unavailable` | **503 DB_UNAVAILABLE** + Retry-After 5 | 500 |
| 40001 / 40P01（重试耗尽） | `conflict_retry` | **503 DB_BUSY** | 500 |
| 42P01（普通错误） | `unknown` | 500 INTERNAL_ERROR（不过度映射） | 500 |

探针 `probe_m1_error_mapping.py`（真实 PG，8 例）：baseline **matched=0/8, all_500=True** →
fix **matched=8/8**（`m1_error_mapping_{baseline,fix}.json`）。其中 57014 与 40001 是**服务端真实产生**的
（`statement_timeout` / REPEATABLE READ 快照过期），不是伪造异常。

**40001 有界重试的生产调用点**：`console/services/telemetry_service.py::ingest_batch`（幂等 upsert，
外裹 SAVEPOINT 使 PG 事务中止后可重试）。探针 `probe_m1_retry.py`：

| 项 | baseline | fix |
|---|---|---|
| `run_with_retry` 生产调用点（AST） | **0 处** | 1 处（`console/services/telemetry_service.py`） |
| 注入真实 40001 后的 attempts | n/a（无调用点） | **2**（首次失败→退避 0.05s→成功） |
| accepted / 落库行数 | n/a | **1 / 1**（重试在请求链路内消化，未冒泡 5xx） |

用例：`test_pg_error_mapping.py`（映射 7 例 + SQLite 回退 2 例 + 未知 1 例 + 反死代码门禁 + 真实 57014 / 40001）。

## 3. MINOR 清账

### m-1 `db/upsert.py::upsert_statement` 死代码 → 统一入口接线
`ingest_batch` 改为 `upsert_statement(...)`（设计 §5.2 唯一入口），不再内联拼
`profile.insert_statement(...).on_conflict_do_update(...)`（与 `profile.insert_statement` 口径统一）。

| 项 | baseline | fix |
|---|---|---|
| `upsert_statement` 生产调用点 | **0** | **1** |
| `telemetry_service` AST 调用计数 | `insert_statement=1, on_conflict_do_update=1` | `upsert_statement=1, insert_statement=0, on_conflict_do_update=0` |
| 行为（同桶两批 2+3） | 1 行 / sample_count=5 | 1 行 / sample_count=5（语义未变） |

证据：`m1_upsert_entry_{baseline,fix}.json`；用例 `test_ingest_batch_uses_unified_upsert_entrypoint`。

### m-2 `db/backup.py` 非空库判定扩到非 `fa_` 同名对象
新增 `_occupied_objects(conn, schema)`（表 / 序列 / 枚举类型）+ `_reject_occupied_target()`：
恢复前就拒绝，而不是等 `pg_restore` 中途撞名（虽有 `--single-transaction` 兜底）。

真实 PG 探针（隔离 schema 里**只**放 `stranger_table` / `stranger_seq` / `stranger_enum`）：

| 判定 | baseline 语义 | fix 语义 |
|---|---|---|
| 命中行数 | **0**（`table_name LIKE 'fa\_%'`） | 3 类对象全部列出 |
| 是否拒绝恢复 | 否（继续走到 pg_restore 才失败） | **是**（`目标库 'probe_target' 非空（已有 3 个对象：1 个表（stranger_table）、1 个序列（stranger_seq）、1 个枚举类型（stranger_enum））：拒绝覆盖…`） |

证据：`m2_occupied_objects_{baseline,fix}.json`；用例 `test_reject_occupied_target_covers_non_fa_objects`（两条矩阵）
+ `test_occupied_objects_sees_non_fa_table_sequence_and_enum`（真实 PG）。

### m-3 `dialect/postgres.py::_alembic_expected_head()` fail-closed
| 项 | baseline | fix |
|---|---|---|
| 脚本链解析失败 | 返回 `None` + 告警「跳过 head 比对」 | 抛 `AlembicHeadUnavailableError` |
| `verify_startup` | **startup_allowed=True**（fail-open） | **startup_allowed=False**，failures 含「无法解析 alembic 迁移脚本 head（fail-closed）」 |
| `migrations_ready` | True（比对被跳过） | False |

探针注入 `ScriptDirectory.from_config` 必抛（模拟脚本目录缺失/损坏），走真实 `verify_startup`。
证据：`m3_head_failclosed_{baseline,fix}.json`；用例 `test_alembic_expected_head_raises_when_script_chain_unparsable`（通用）
+ `test_startup_refuses_when_alembic_head_unknown`（真实 PG）。

### m-4 0013/0014 `user_version` 与 head=0014 语义对齐
口径：**SQLite `user_version` 跟随 alembic head（head 号 == user_version）；PG 不写 `user_version`**
（PG 的事实源仍是 `alembic_version`）。0013 downgrade→12/upgrade→13，0014 downgrade→13/upgrade→14，`PRAGMA` 仅 SQLite 分支执行。

| 项 | baseline | fix |
|---|---|---|
| head | `0014_backup_metadata` | `0014_backup_metadata` |
| `PRAGMA user_version` | **12**（分叉） | **14**（对齐） |
| 逐级降级 0014→0013→0012 | 12 / 12 / 12 | **14 → 13 → 12** ✓ |

证据：`m4_user_version_{baseline,fix}.json`；相关用例期望同步更新（`test_db_schema.py`、`test_console_api.py`、`test_skill_model_schema.py`）。

## 4. 双矩阵（0 failed）

| 矩阵 | 结果 | 时长 | JUnit |
|---|---|---|---|
| SQLite 过渡期回归（`-m "not pg_only"`） | **1437 passed / 2 skipped / 44 deselected / 0 failed**（exit 0） | 599.04s | `var/test-evidence/w3fix/sqlite_matrix.xml` |
| **PostgreSQL 16.16（发布基线，`-m "not sqlite_only"`）** | **1292 passed / 6 skipped / 185 deselected / 0 failed**（exit 0） | 798.21s | `var/test-evidence/w3fix/postgres_matrix.xml` |

- PG 的 6 个 skip 全部是「本机无 `pg_dump`/`pg_restore` 客户端」（备份演练类，环境限制，非失败）。
- PG 首跑曾出现 2 failed：其一为本卡用例文案断言（已修 `06f3a7c`）；其二
  `test_groups_canary::test_canary_member_not_ready_stops_expansion` 单跑 1 passed，
  判定为「SQLite 与 PG 矩阵同时在同一 worktree 并发跑」造成的干扰；**单独重跑 PG 全量 0 failed**。

## 5. 凭据零泄漏

`probes/scan_credentials.py`：扫描 fix 工作树全树 + `var/test-evidence`（JUnit/日志）+ 本证据目录 +
`/opt/data/projects/flash-agent/docs`，共 **1660 个文件**（跳过二进制），对 owner/app/backup 三个口令
字面量逐字节匹配 → **命中 0**（`security_scan_fix.json`）。

## 6. 文件清单

| 文件 | 内容 |
|---|---|
| `b1_startup_log_{baseline,fix}.json` | B-1 启动日志口令命中/脱敏形态 |
| `m1_error_mapping_{baseline,fix}.json` | 8 例 API 映射（构造 + 服务端真实 57014/40001） |
| `m1_retry_{baseline,fix}.json` | `run_with_retry` 生产调用点 + 真实 40001 重试行为 |
| `m1_upsert_entry_{baseline,fix}.json` | `upsert_statement` 唯一入口 + 累加语义 |
| `m2_occupied_objects_{baseline,fix}.json` | 非空库判定（非 fa_ 对象） |
| `m3_head_failclosed_{baseline,fix}.json` | head 解析失败 fail-open → fail-closed |
| `m4_user_version_{baseline,fix}.json` | user_version / head 对齐 + 逐级降级 |
| `security_scan_fix.json` | 凭据扫描（1660 文件 0 命中） |
| `probes/*.py` | 8 个可复跑探针（含公共件 `_probe_common.py`） |

## 7. 范围外发现（未在本卡修改，需 lead 决策）

`deploy/entrypoint-console.sh:14` 无条件执行 `python -m console.db.fsguard --database-url "$FA_DATABASE_URL"`，
而 `fsguard.database_path()` 对非 SQLite 方言 **fail-closed** → PG 部署下容器入口 `exit 1`（Console 起不来）。
复现：`python -m console.db.fsguard --database-url "postgresql+psycopg://…"` → `ERROR Console 热库仅支持 SQLite…`，`exit=1`。
建议：入口按方言跳过 fsguard（PG 用 profile 的连通性/版本/扩展预检），或 fsguard 对非 SQLite 返回
`SKIP`（reason=`non-sqlite-dialect`，非「通过」）。
