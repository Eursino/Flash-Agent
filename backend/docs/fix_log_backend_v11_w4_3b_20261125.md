# Fix log — v1.1 W4-3b：迁移入口补 pg_advisory_lock（会话级单迁移者）

- 任务：`t_1dbcf6b4`（backend_dev），lead 裁决卡 `t_950891c8` = **选项 1「补实现」**
- 基线：`main@371c471`（W4-3 审查合入后 HEAD），分支 `v1.1/w4-3b`（隔离 worktree，未 push、未改 main）
- 设计依据：`docs/design/v1.1/01_postgresql_migration.md` §8；裁决记录
  `docs/decision_v11_migration_single_migrator_20261125.md`
- 日期：2026-11-25（UTC）

---

## 1. 问题

设计 §8 要求「PG 模式先 `SELECT 1` + 版本检查，再 `alembic upgrade head`；并发启动用
`pg_advisory_lock` 保证只有一个迁移者」。W4-3 审查（`t_0a3d1ac8`）按代码事实确认**两项都没实现**：

- `scripts/migrate_and_bootstrap.py` 的 PG 分支只有 `validate_database_url()` → `alembic upgrade head`
  → bootstrap，**无锁、无迁移前预检**；
- 预检（连通性/版本/扩展）只在 `verify_startup`（uvicorn lifespan）= **迁移之后**，版本过低或缺
  `vector` 的库会在 DDL 中途失败。

并发后果（真实失败模式）：两个 `alembic upgrade head` 同读 `alembic_version` 并发 apply DDL →
`already exists` / 唯一约束冲突 / 先提交的 revision 无法回滚 → 半迁移 schema；并发 bootstrap 撞
角色/管理员唯一约束。部署文档因此只能写「不要并发」的人工护栏。

## 2. 改动

### 2.1 `scripts/migrate_and_bootstrap.py`（唯一产品代码改动）

| 项 | 实现 |
|---|---|
| 锁形态 | **会话级** `pg_advisory_lock(bigint)`，持锁连接**独立**：`NullPool` + `AUTOCOMMIT`，不走业务连接池、不与 alembic（`engine_from_config`）/bootstrap 引擎共用；覆盖 `upgrade` + `bootstrap` 全程；`finally` 中显式 `pg_advisory_unlock` + `close()`（连接断开亦自动释放，双保险） |
| 固定 key | `MIGRATION_LOCK_KEY = 0x46414D4947524154`（ASCII `"FAMIGRAT"`，十进制 5062412433265672532），常量注释含碰撞分析：运行期是 `pg_advisory_xact_lock(hashtext(text))`，`hashtext` 返回 int4 → 符号扩展后 ∈ [-2^31, 2^31-1]，本常量 > 2^31-1 → **零碰撞** |
| 迁移前预检（取锁之前） | `SELECT 1` 连通性 + `server_version_num >= min_server_version()` + `required_extensions()` 全部就位。判据**复用** `console.db.dialect.postgres` 的两个函数（`FA_PG_MIN_SERVER_VERSION` 默认 15 / `FA_PG_REQUIRED_EXTENSIONS`），**不硬编码 16**；失败 `exit 2` + 中文文案，**不回显 URL** |
| 等待者语义 | 取锁后重读 `alembic_version`（`MigrationContext.get_current_revision()`，用持锁连接做 autocommit 读数）；已在目标 revision → 跳过 `upgrade`、直接幂等 bootstrap；两进程均 `exit 0` |
| 顺带修复（本卡实测发现） | `alembic_config()` 的 `cfg.set_main_option("sqlalchemy.url", url)` 走 configparser 插值：URL 内含 `%`（口令百分号编码、`options=-csearch_path%3D<schema>`）时直接 `ValueError: invalid interpolation syntax`，并且**报错信息里带原始 URL（含口令）**。改为先 `%` → `%%` 转义再 set（真实连接 URL 由 `-x db_url` 原样传 env.py，不受影响） |
| 日志 | `[migrate] 已取得迁移锁 pg_advisory_lock(<key>)（会话级，独立连接）` / `[migrate] 执行 alembic upgrade head（current=None）` / `[migrate] alembic current=<x> 已在目标 <x>：跳过 upgrade（幂等；并发启动时即等待者语义）` / `[migrate] 已释放迁移锁 …` / `[db-preflight] ERROR …` |

范围边界遵守：未动运行期临界区（`pg_advisory_xact_lock`）、`verify_startup`、`console/`、`runtime/`、
`node/`、`shared/`；`deploy/entrypoint-console.sh` 的 echo 文案本身已成事实，无需改。

### 2.2 新增并发/预检用例 `tests/test_migrate_bootstrap_lock.py`（7 条）

| 用例 | 断言要点 |
|---|---|
| `test_lock_key_is_frozen_design_constant` | key == `0x46414D4947524154` == 5062412433265672532，且 > 2^31-1（与 int4 运行期 key 零碰撞） |
| `test_waiter_blocks_on_same_key_then_proceeds` | 测试进程手工持锁 → 迁移子进程在**同一 key** 上排队（`pg_locks` `granted=false` 且 `(classid<<32)|objid == key`）、且未退出；释放后 `exit 0`、执行了 upgrade、head 到位 |
| `test_two_processes_same_fresh_db_run_one_migration` | **子进程级**并发（`subprocess.Popen` ×2，同 fresh schema）：`exit [0,0]`、`[migrate] 执行 alembic upgrade` **恰 1 次**、`跳过 upgrade` **恰 1 次**、`already exists / UniqueViolation / DuplicateTable / Traceback` **各 0 次**、`alembic_version` 单行 == 代码 head、`fa_roles` 恰 6 行、`fa_` 表数 ≥ 30 |
| `test_rerun_on_head_is_idempotent` | 已在 head 重跑：跳过 upgrade、`roles_created=0`、`exit 0` |
| `test_preflight_rejects_missing_required_extension` | `FA_PG_REQUIRED_EXTENSIONS=vector,w43b_absent_extension` → `exit 2` + 「缺少必需扩展」，且在**取锁之前**（无「已取得迁移锁」日志） |
| `test_preflight_rejects_low_server_version` | `FA_PG_MIN_SERVER_VERSION=9999` → `exit 2` + 「版本过低」+ `server_version_num=` |
| `test_preflight_unreachable_database_does_not_echo_url` | 不可达库 → `exit 2` + 「无法连通数据库」，输出里**既无口令也无 host:port** |

用例全部走**子进程**（不是 in-process 调 `main()`）：会话级锁的语义与「进程 = 连接 = 锁持有者」强相关，
同进程内复用连接无法证伪。

**既有用例连带更新 1 条**（`tests/test_fsguard_cli_redaction.py::test_migrate_script_does_not_call_fsguard_on_pg_dsn`）：
它原来用不可达 DSN（`db.internal.invalid`）在**进程内**调 `main()` 并断言 `code == 0`（只验证「PG 路径不碰
fsguard」）。新预检按裁决第 3 条对不可达库 fail-closed `exit 2`，该断言失效——改为用**真实隔离 schema**
的 DSN（预检 + 取锁真跑，`command.upgrade`/bootstrap 仍 mock），断言意图（不调 fsguard、upgrade 仍被调用、
stderr 无 fsguard）不变，语义更接近生产。这是本次首轮矩阵唯一的 1 failed，复跑该文件 **6 passed**。

### 2.3 文档同步

| 文件 | 改动 |
|---|---|
| `docs/deployment/02_console.md` §5 开头引用块 | 「迁移工具**没有** advisory lock … 不要并发起多个 `migrate_and_bootstrap.py`」→「会话级 `pg_advisory_lock` 保证单迁移者，并发启动安全（等待者确认 head 后幂等 bootstrap，两进程均 exit 0）；取锁前先做 SELECT 1 + 版本 + 必需扩展预检」 |
| `docs/deployment/02_console.md` §5.1「单迁移者」段 | 同上口径重写，并说明「等锁会让启动变慢，仍建议把迁移耗时压在发布窗口内」 |
| `docs/deployment/11_sqlite_to_pg_migration.md`（W4-3 R1 M-1） | 退出码表：`--fresh` 遇到非空库从 `2` 移到 `1`（代码抛 `MigrationError`→exit 1）；`2` 只留真正 `UsageError`（缺 `--yes`、`--source` 非落盘 SQLite、`--rollback` 与 `--allow-empty-json/--fresh/--resume` 组合、`--upgrade-destination` 同源/已存在） |
| 同上（M-2） | §2.4「7 项校验」按 `VERIFY_CHECKS` 重写为 `row_counts / content_fingerprint / pk_set_hash / secret_ciphertext / alembic_head / foreign_keys / business_invariants`；**JSON 列形状**移到 §1 前置检查第 8 行（preflight 闸门 `source_json_shape`，不属于 `--verify-only`） |
| 同上（M-3） | 「产物默认 `<源库>.upgraded.db`」→「`<源库去扩展名>.upgraded.db`（`…/flash_agent_console.db` → `…/flash_agent_console.upgraded.db`）」，3 条 `--source` 示例同步改成 `flash_agent_console.upgraded.db` |
| `docs/fix_log_backend_v11_w4_3_20261125.md` / `docs/evidence/v11_w4_3/README.md` | 各加一段**日期标注的取代说明**（历史记录保留原文，避免改写 W4-3 当时事实） |

设计 §8 **未改**（口径不变，本次是补实现）；`05_runtime.md` 无迁移口径，未动。

### 2.4 证据包 `docs/evidence/v11_w4_3b/`

`README.md` + `scripts/`（并发探针 / pg_locks 解码探针 / 变异生成器 / 变异 A/B 脚本 / 凭据扫描）
+ `probe_after.json`（修复后）、`probe_mutation.json`（去锁变异）、`probe_baseline_main.json`（基线）、
`pg_locks_probe.log`、`lock_tests.log|xml`、`pg_matrix.log|postgres_matrix.xml`、`mutation_ab.log`、`credentials_scan.log`。

## 3. 证伪（修复前红 / 修复后绿）

同一并发探针（两子进程、同 fresh schema、同时启动）：

| 版本 | exit codes | 执行 upgrade 次数 | 跳过 upgrade | 错误签名 | fa_ 表 | roles |
|---|---|---|---|---|---|---|
| 基线 `main@371c471` | **1, 1** | 0 | 0 | `invalid interpolation syntax` ×2（configparser 直接把 URL+口令打进 stderr，见 §5） | 0 | 无 |
| 变异：修复版**去掉锁**（其余不变） | **1, 0** | **2** | 0 | `already exists` ×2、`UniqueViolation(pg_type_typname_nsp_index)` ×1 | 36（半迁移后由另一进程补齐） | 6 |
| 修复版 | **0, 0** | **1** | **1** | 0 | 36 | 6 |

变异版跑新用例：`2 failed`（`test_two_processes_same_fresh_db_run_one_migration` 与
`test_waiter_blocks_on_same_key_then_proceeds`），修复版 `7 passed` —— 用例对锁有区分力。

## 4. 测试与矩阵

- 新增用例：`tests/test_migrate_bootstrap_lock.py` → **7 passed**（12.30s）
- 入口无关回归：`tests/test_script_entrypoints.py` → **5 passed**（含 DEF-012 sys.path 引导 AST 断言、`--help` 冒烟）
- 既有用例连带更新后复跑：`tests/test_fsguard_cli_redaction.py` → **6 passed**
- PG 全量矩阵（`scripts/test_matrix.sh postgres`，唯一发布基线）：
  **1420 passed / 8 skipped / 0 failed / 1428 collected（848.21s）**
  - 首轮（既有 fsguard 用例未更新前）：1419 passed / 1 failed / 8 skipped —— 唯一 failed 就是
    `test_migrate_script_does_not_call_fsguard_on_pg_dsn`（见 §2.2 末段），修复该用例后复跑该文件 6/6，
    再跑全量第二轮得 0 failed。两轮日志都在证据里（`pg_matrix_run1_collateral_fail.log` / `pg_matrix.log`）。

## 5. 凭据

`docs/evidence/v11_w4_3b/scripts/leak_scan.py`（用 `secret/pg.env` 的 3 个真实口令逐字节扫描
「本卡全部改动 + 证据产物」）：**files_scanned=26 / bytes=527175 / secrets=3 → verdict=NONE（0 命中）**。

> 扫描过程中真实命中 1 处并已消除：基线脚本的 configparser 异常把**原始 URL（含口令）**写进 stderr，
> 被并发探针原样收进证据 JSON。现 ① 产品侧用 `%`→`%%` 转义消除该异常路径，② 证据探针对
> `scheme://user:pass@` 形态统一脱敏为 `***`。产品代码与文档里 0 处真实口令。

## 6. 已知限制 / 后续

1. 迁移锁是**每数据库一把**（advisory lock 作用域是 database，不是 schema）：多 schema 共存时迁移也会
   串行，语义正确但不同库之间不互相影响。
2. 等锁没有超时（有意）：迁移必须跑完，不能中途放弃；如需可观测性可另加 `pg_locks` 监控告警。
3. 预检不覆盖 TLS/`synchronous_commit`/只读从库/`alembic head` —— 这些仍由迁移后的
   `verify_startup` fail-closed（本卡只把「连通性/版本/扩展」提前到迁移前，范围见裁决第 3 条）。
