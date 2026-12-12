# Fix log — v1.1 W4-3c：W4-3b R1 四 MINOR 加固（含 A-3 `%` 插值口令回显）

- 任务：`t_ce2db686`（backend_dev）
- 基线：`backend main@aa84b5c`（W4-3b 合入后 HEAD），分支 `v1.1/w4-3c`（隔离 worktree，未 push、未改 main）
- 依据：`docs/code_review_report_v11_w4_3b_r1.md` §MINOR（正文 M-1/M-2/M-3/M-4 + 附录 A.8 A-1…A-4，
  其中 **A-1≡M-2、A-2≡M-1**，A-3/A-4 为附录新发现）
- 日期：2026-11-26（UTC）

---

## 1. 四项 MINOR 的修复

| 编号 | 报告位置 | 问题 | 本卡处置 |
|---|---|---|---|
| **A-3**（security MINOR，优先） | `scripts/backup_restore_drill.py:67`、`tests/e2e/harness.py:175` | 旁路入口仍写未转义的 `sqlalchemy.url`：DSN 含 `%` 时 `Config.set_main_option` 抛 `ValueError: invalid interpolation syntax`，**异常文本含整条 URL（含真实口令）** → 演练/e2e 既跑不起来又泄漏凭据 | **修复**：新增公共实现 `console/db/alembic_url.py`（`escape_alembic_url` / `set_alembic_url`），两处旁路 + 主入口 + conftest 共 4 个调用点统一调用；`%%` 只作用于 configparser 占位值，真实连接仍由 `-x db_url` / `FA_DATABASE_URL` 原样传递 |
| **A-4** | `tests/test_migrate_bootstrap_lock.py:258` | 表数断言 `>= 30` 弱于卡面「36 表」不变量（漏建 6 张表仍绿） | **修复**：改精确 `== 36`（`EXPECTED_FA_TABLES`），并新增 `test_fa_table_inventory_matches_metadata` 把常量与 `Base.metadata` 绑定（元数据/迁移漂移时先失败，不必等 PG 矩阵） |
| **A-1**（≡ M-2） | `scripts/migrate_and_bootstrap.py:216-223`（旧） | `finally` 忽略 `pg_advisory_unlock` 返回值、只要连接非 None 就打印「已释放迁移锁」；取锁失败（超时/权限/断开）时日志与事实不符 | **修复**：`acquired` 标志（仅取锁成功后置真，才解锁/打印）；`.scalar()` 校验 unlock 布尔值，`false` → `WARNING … 当前会话并未持有该锁（可能被服务端断开/回收）`；取锁失败路径不再触碰锁日志 |
| **A-2**（≡ M-1） | `scripts/migrate_and_bootstrap.py:205-208`（旧） | 取锁无 `lock_timeout`、等待期零日志 → 持锁者卡死时容器入口**静默 hang** | **修复**：①取锁前打印 `[migrate] 开始获取迁移锁 …（会话级、独立连接；最长等待 N s）`（`flush=True`）；②`SELECT set_config('lock_timeout', :v, false)`（参数化，避免 `SET` 不支持绑定）默认 900s，`FA_MIGRATION_LOCK_TIMEOUT_SECONDS` 可覆写、非法值 fail-closed exit 2；③超时（SQLSTATE `55P03`，`exc.orig.sqlstate`）映射 `MigrationLockError` → exit 2，并从 `pg_locks` 解出**持有者 pid** 写进文案（排障线索，非凭据） |

### 其余 MINOR 的登记

| 编号 | 处置 |
|---|---|
| **M-3**（缺「迁移中途失败 → 锁释放」回归用例） | **顺带补齐**：`test_lock_released_when_migration_fails_midway` —— `--revision <不存在>` 走「已持锁 → 失败 → 释放」路径，断言「已取得」先于「已释放」且事后 `pg_try_advisory_lock=true` |
| **M-4**（历史 fix log / 证据 README 保留旧口径 6 处） | **登记豁免（不改）**：6 处全部是历史记录且每处都已标注「已被 W4-3b 取代」；改写历史记录会破坏审计链。运行口径唯一来源 `docs/deployment/` 当时即 0 残留（R1 §2 表已核）；本卡新增文档同样用现行口径 |

## 2. 改动文件

| 文件 | 改动 |
|---|---|
| `console/db/alembic_url.py` | **新增**：`%`→`%%` 转义唯一实现 + 为什么转义/为什么安全的说明（含「不要再各处手写 replace」约定） |
| `scripts/migrate_and_bootstrap.py` | `alembic_config()` 改用 `set_alembic_url`；`migration_lock()` 补等待日志 + `lock_timeout` + 持有者 pid 诊断 + `acquired`/unlock 返回值校验；新增 `LOCK_WAIT_TIMEOUT_SECONDS_DEFAULT`、`lock_wait_timeout_seconds()`、`_sqlstate()`、`_advisory_lock_holder_pid()` |
| `scripts/backup_restore_drill.py` | `alembic_upgrade()` 改用 `set_alembic_url`（A-3 旁路 1） |
| `tests/e2e/harness.py` | `ConsoleHarness.migrate()` 改用 `set_alembic_url`（A-3 旁路 2） |
| `tests/conftest.py` | `alembic_config()` 改用 `set_alembic_url`（去重，避免第四次手写） |
| `tests/test_migrate_bootstrap_lock.py` | A-4 精确表数 + 元数据同源用例；A-1 取锁失败不谎报释放；A-2 超时/等待日志/非法 env；M-3 中途失败释放；`_argv/_run/_spawn` 支持 `--revision` |
| `tests/test_alembic_url_escape.py` | **新增** 6 条：转义往返语义、缺陷面 canary（未转义必抛含口令的 ValueError）、无 `%` 幂等、两个旁路入口、**「口令含 %」真角色端到端 exit 0 + 无泄漏** |
| `docs/deployment/02_console.md` | §5.1 补「等锁有上限、等待期有日志」：日志样例、`FA_MIGRATION_LOCK_TIMEOUT_SECONDS`（默认 900s、非法 fail-closed）、释放日志真实性口径 |
| `docs/evidence/v11_w4_3c/` | 证据包（A/B 探针 + 用例日志 + PG 矩阵 + 凭据扫描 + 探针脚本） |

未触碰：运行期临界区（`pg_advisory_xact_lock`）、`verify_startup`、业务 API、`deploy/` compose、迁移链（无新 revision）。

## 3. 关键实现细节（供审查复核）

1. **转义只影响 ini 占位值**：`env.py::_database_url()` 的优先级是 `-x db_url` > `FA_DATABASE_URL` > ini，
   迁移入口恒用 `-x`（`cmd_opts=x=[f"db_url={url}"]`），因此 `%%` 不会改动真实连接串；
   `tests/test_alembic_url_escape.py::test_escape_roundtrip_restores_original_url` 断言
   `cfg.get_main_option("sqlalchemy.url")` 读回**逐字节等于**原始 URL（configparser 会还原 `%%`→`%`）。
2. **`lock_timeout` 用 `set_config` 而非 `SET`**：`SET lock_timeout = :v` 不支持绑定参数；
   `SELECT set_config('lock_timeout', :value, false)` 全程参数化，无 SQL 注入面。
3. **SQLSTATE 取值**：SQLAlchemy 的 `OperationalError` 自身没有 `sqlstate`，要取 `exc.orig.sqlstate`
   （`_sqlstate()` 两处都试）。只对 `55P03 lock_not_available` 走「等锁超时」文案，其余失败保持原
   「无法取得迁移 advisory lock（<异常类型>）」且不回显 URL。
4. **持有者 pid 解码**：bigint advisory lock 在 `pg_locks` 拆成两个 int4，
   `((classid::bigint << 32) | objid::bigint) = :key` 且 `granted` → `pid`；查不到返回 `None`
   （文案改为「未能定位持锁会话」），纯诊断，不影响 fail-closed。
5. **释放日志**：`acquired=True` 后才 unlock；`.scalar()` 为 `false` 时打 WARNING（不再打印「已释放」）。

## 4. 验证（均为本卡实跑）

| 项 | 命令 / 方式 | 结果 |
|---|---|---|
| 定向用例 | `pytest -o addopts="" tests/test_alembic_url_escape.py tests/test_migrate_bootstrap_lock.py` | **18 passed / 0 failed**（20-22s） |
| A-3 前后对照 | `docs/evidence/v11_w4_3c/scripts/w43c_probe_evidence.py`（基线树 `@aa84b5c` vs 本卡树） | 基线：`drill`/`harness` 均 `ValueError` + `error_is_interpolation=true` + **`error_contains_password=true`**；本卡：`ok=true`、36 张 `fa_` 表 |
| A-2 静默 hang | 同上（持锁 5s 观测） | 基线 `silent_hang=true`（5s 内零输出且仍存活）；本卡 `has_wait_log=true`、`silent_hang=false` |
| A-1 谎报释放 | 同上（持锁 + `-cstatement_timeout=500`） | 基线 `claims_release=true`（未持锁却打印已释放）；本卡 `claims_release=false` |
| A-4 | 并发用例 + 元数据同源用例 | `== 36`（`Base.metadata` 亦 36） |
| 「口令含 %」端到端 | `test_percent_password_role_end_to_end`（新建 LOGIN 角色，口令 `W43c%12%cd-…`，URL 内编码为 `%25`） | 子进程 `migrate_and_bootstrap.py` **exit 0**、36 张表、输出无口令/无编码口令/无整条 URL、无 `invalid interpolation syntax` |
| PG 全量矩阵 | `pytest -o addopts="" -m "not sqlite_only"`（PG 矩阵，`--junitxml`） | 见 §5 |
| 凭据扫描 | `docs/evidence/v11_w4_3c/scripts/w43c_scan_secrets.py`（3 个真实口令逐字节 + DSN/异常签名） | **TOTAL_SECRET_HITS=0** |

## 5. PG 矩阵与凭据

**PG 全量矩阵（本卡实跑一次）**：`1431 passed / 8 skipped / 0 failed / 0 errors，1439 collected，850.78s`
（PG 16.16，每个用例独立 schema；命令见 `docs/evidence/v11_w4_3c/README.md` §4）。
较 W4-3b 的 1420 passed / 8 skipped 多 **11 passed** = 本卡新增用例（6 条 A-3 + 5 条 A-1/A-2/A-4/M-3），
**非回归**。8 个 skip 全部是环境产物、与改动面无关：

| skip 原因 | 条数 | 说明 |
|---|---|---|
| `PG 升级/回滚链路需要 pg_dump/pg_restore` / `pg 客户端工具不可用` | 6 | 本机 PATH 无 `pg_dump`/`pg_restore`（W4-3b 同等条件下也是 8 skip；R1 用 shim 才多跑 6 条）。本卡未触碰备份链路代码 |
| `/opt/data/profiles/backend_dev/cache/docs/contracts/openapi.json 不存在（仅本仓库内副本必测）` | 1 | worktree 外的契约副本缺失（本卡未改路由，仓库内副本照测并通过） |
| `64 位平台上 c_long/c_ulong 读数一致，无法复现符号位问题` | 1 | 已知平台限制 |

**凭据扫描**：`TOTAL_SECRET_HITS=0`（3 个真实口令逐字节 × 17 个改动/新增/证据文件；同时统计
`postgresql+psycopg://` 与 `invalid interpolation syntax` 出现次数，均不含口令）。
明细：`docs/evidence/v11_w4_3c/credentials_scan.log`。

## 6. 纪律

- 分支 `v1.1/w4-3c`（worktree `/opt/data/profiles/backend_dev/cache/scratch/w4-3c`），基线 `aa84b5c`；
  **未 push、未改 main**。
- 提交只 `git add --` 本卡涉及路径。
- 探针/临时脚本仅在 `cache/scratch` 与 `docs/evidence/v11_w4_3c/scripts/`，不含凭据。
