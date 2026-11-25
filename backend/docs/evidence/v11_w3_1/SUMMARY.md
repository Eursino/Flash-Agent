# v1.1 W3-1 · PG 方言契约 + registry + SQLite profile 等价搬迁（交付摘要）

- **卡**：`t_d3a1286d` · `[v1.1][W3-1]` · backend_dev
- **分支**：`v1.1/w3`（隔离 worktree `.worktrees/t_d3a1286d`），基线 `main@589940a`，**未 push、未改 main**
- **commit**：
  - `02e33de` — cherry-pick `3908f62`（设计卡 `t_d2a082db` 的审计工具 + 自测；该 commit 未在 main 上，W3-1 门禁依赖它）
  - `1dbdf51` — 本卡实现（19 files，+ 新增 `console/db/dialect/` 与 `tests/test_dialect_registry.py`）
- **裁决**：D1=A（PG 唯一目标；SQLite 仅过渡期回归方言，W3-7 移除）。本卡**零业务行为变化**，PG 实跑留 W3-2。

## 1. 交付内容

### 1.1 方言契约 + registry（新模块）

| 文件 | 内容 |
|---|---|
| `console/db/dialect/contracts.py` | `StorageProfile` 协议 + `DbErrorKind` + `DialectCapabilities`：引擎创建 / 连接初始化 / 启动预检 / 事务开启（`begin_immediate`/`try_*`/`holds_write_gate`）/ JSON 列类型 / upsert 语句工厂 / 备份（导出/校验/恢复）/ 容量（快照/断言/文件路径）/ 错误映射 / 版本追踪 / `/ready` 健康块 |
| `console/db/dialect/sqlite.py` | **全部** SQLite 专有逻辑的唯一归属地（见 §3 搬迁清单）+ `SQLiteProfile` 实现 |
| `console/db/dialect/postgres.py` | PG 骨架：能力位（无写闸/无 BEGIN IMMEDIATE/无 user_version/无文件备份/无 fsguard、有 advisory lock）、`JSONB`、`postgresql.insert`、SQLSTATE 映射（53100/53200→DISK_FULL、53300→BUSY、57P03 等→UNAVAILABLE、40001/40P01→CONFLICT_RETRY 且可重试）；未实现的引擎/预检/备份/容量/健康显式 `NotImplementedError`（W3-2/3-4 填充） |
| `console/db/dialect/__init__.py` | registry：`get_profile(url\|Engine\|Connection\|Session)`、`dialect_name`、`create_db_engine`、`local_database_path`；未知方言/空串/畸形 URL **fail-closed**，错误信息只带 scheme（**不含密码**） |
| `console/db/base.py` | 只留 `Base` + 同名 re-export 门面（`begin_immediate`/`GatedSession`/`_WRITE_GATE`/`write_gate_timeout_ms` 等 30+ 符号不变 → v1.0 调用点与测试零改动） |

PRAGMA 基线、写闸、`BEGIN IMMEDIATE`、busy_timeout、fsguard 调用、`user_version`、文件级备份委托全部搬入 `dialect/sqlite.py`；`create_db_engine` 不再硬编码 `startswith("sqlite:")`，改为 registry 选 profile。

### 1.2 业务层 0 处方言判断（静态门禁）

| 调用点 | 改造 |
|---|---|
| `console/api/routes/health.py` | `/ready` 的 `database` 块 → `profile.health(engine)`；空间块 → `profile.capacity(engine)`（字段/顺序与 v1.0 逐字一致，含 `busy_timeout_role=backstop`、`table_count`） |
| `console/services/backup_service.py` | 备份前空间预检 → `profile.local_file_path` + `profile.assert_capacity`（`StorageFullError`→507 语义不变） |
| `console/services/telemetry_service.py` | `sqlite_insert(...)` → `profile.insert_statement(Model)`（`ON CONFLICT DO UPDATE` 语义不变） |
| `console/services/skill_backfill_service.py` | 快照目录 URL 解析 → `console.db.dialect.local_database_path`（非文件方言/畸形 URL 回落 `var/`，与旧 `startswith` 兜底等价） |
| `console/main.py` | lifespan 的 fsguard 调用 → `profile.verify_startup(...)`（仍传 `settings.db_fs_guard_enabled`；网络盘拒绝启动行为不变），并打印 `storage_profile=/schema_version=/write_gate=` |

审计工具新增收敛门禁：`scripts/audit/audit_sqlite_coupling.py --max-business-adapter 0`，统计范围为 `console/api/`、`console/services/`、`console/control/`、`runtime/`；报告新增 `confinement.business_adapter[]` 与 `totals.product_adapter_business`，Markdown 汇总同步。

### 1.3 依赖

`psycopg[binary]>=3.2` 已入 `pyproject.toml`（主依赖）与 `requirements.txt`。**注意**：本机共享 venv 尚未安装 psycopg（`import psycopg` → ModuleNotFoundError）；W3-1 不做 PG 实跑，安装与真实 PG 验证属 W3-2。PG profile 在缺驱动时也不会被 SQLite 路径触及（registry 只在 PG URL 时选择它，且 `create_engine` 先做 URL 校验再 `NotImplementedError`）。

## 2. 验证证据（真实命令输出）

环境：`.venv/bin/python`（Python 3.13.5 / SQLAlchemy 2.1.9），在 worktree 内 `PYTHONPATH=$PWD` 执行。

### 2.1 基线对照

| 项 | 命令 | 结果 |
|---|---|---|
| 基线（`02e33de`，= main@589940a + 审计工具） | `python -m pytest -o addopts="" --junitxml=w3_base.xml` | **1370 tests / 1368 passed / 2 skipped / 0 failed**（528s） |
| 本卡（`1dbdf51`） | `python -m pytest -o addopts="" --junitxml=w3_full.xml` | **1393 tests / 1392 passed / 1 skipped / 0 failed**（568s） |

- 新增用例：`tests/test_dialect_registry.py` **21** 例 + 审计门禁 **2** 例 = **+23**（1370→1393，数字吻合）。
- skip 差异：基线 2 条 = `test_f_type_read_is_unsigned`（平台探测）+ `test_contract_matches_live_app_spec[<worktree 外第三份契约副本>]`（该副本在基线 worktree 中不存在）；本卡 1 条 = 平台探测。**无 failed/error**。
- 明细见 `baseline_junit.txt` / `full_junit.txt`。

### 2.2 审计门禁（业务层 adapter = 0）

```bash
python scripts/audit/audit_sqlite_coupling.py --out audit_coupling.json --max-business-adapter 0
# [audit] OK business_adapter=0 <= 0   (exit 0)
```

| 指标 | 基线（main + 审计工具） | 本卡后 | 说明 |
|---|---:|---:|---|
| 扫描文件 | 287 | 291 | +dialect 4 文件 |
| 产品 blocking | 151 | 153 | 逻辑未新增；`sqlite_dialect` 2 处随 `insert` 工厂进入 `console/db/dialect/sqlite.py`（仍属 `console/db/`） |
| 产品 adapter | 49 | 49 | 业务层 6 → **0**；6 处全部转入 `console/db/`（dialect/profile） |
| **业务层 adapter** | **6** | **0** | `console/api/routes/health.py` ×3、`console/services/backup_service.py` ×1、`console/services/skill_backfill_service.py` ×2 |

完整明细：`audit_coupling.json` / `audit_coupling.md` / `audit_gate.txt`。

### 2.3 聚焦回归（先于全量，快速定位）

`pytest tests/test_db_schema.py tests/test_backup.py tests/test_def005_writegate_lifetime.py tests/test_write_gate_config.py tests/test_minor04_last_good_preflight.py tests/test_review_fixes.py tests/test_review_r2_fixes.py tests/test_info05_read_after_write.py tests/test_storage_failclosed.py tests/test_fs_guard.py tests/test_skill_backfill.py tests/test_n11_health_wiring.py tests/test_openapi_contract_sync.py tests/test_console_api.py` → **227 passed / 1 skipped / 0 failed**（44s）。

`test_openapi_contract_sync` 通过 → `/ready` 路由与字段变更未破坏 OpenAPI 契约（paths 数不变）。

## 3. 等价搬迁清单（SQLite → `dialect/sqlite.py`）

| 逻辑 | 原位置（main@589940a） | 现位置 | 保留方式 |
|---|---|---|---|
| 引擎创建（池参数、`_ensure_wal`、`_install_pragmas`） | `base.py:172-277` | `dialect/sqlite.py`（`create_engine_for_url`） | 代码原样搬迁，仅函数改名 |
| PRAGMA 基线（DEFERRED/synchronous/foreign_keys/busy_timeout） | `base.py:172-192` | 同上 | 原样 |
| 进程内写闸（`_WRITE_GATE`/`GatedSession`/事件释放） | `base.py:85-102,462-697` | 同上 | 原样（**同一对象** re-export，测试 `base._WRITE_GATE` 断言仍有效） |
| `BEGIN IMMEDIATE` / `try_begin_immediate` | `base.py:622-688` | 同上 | 原样 |
| busy_timeout 预算函数 | `base.py:382-459` | 同上 | 原样 |
| `read_pragmas` / `user_version` | `base.py:726-735` | 同上（+ profile.health 组合） | 原样 |
| fsguard 调用 | `main.py` lifespan | `SQLiteProfile.verify_startup` | 同一函数、同一 `enabled` 入参 |
| 文件级在线备份 | `console/db/backup.py` | `SQLiteProfile.export/verify/restore_backup` 委托 | 备份实现未动（W3-4 PG 化） |
| 容量预检 | `storage.assert_engine_storage` / `storage_status` | `profile.assert_capacity` / `profile.capacity` | 同一函数委托 |
| `console/db/models.py` / `migrations/env.py` 的 SQLite DDL 与 PRAGMA | 未动 | 未动 | W3-3 负责双方言化（models CHECK / env.py PRAGMA 仍为 blocking，按计划留到 W3-3） |

## 4. 未纳入本卡（按设计波次移交）

- PG 引擎/池/`SET statement_timeout`/启动预检/`alembic_version`/备份/`/ready` PG 字段 → **W3-2 / W3-4**；
- 迁移文件双方言化（0001–0012）、`models.py` 的 `json_valid` CHECK → `JSONDoc` → **W3-3**；
- `console/api/errors.py` 的 `sqlite3.OperationalError` 处理器切到 `profile.map_db_error` → **W3-4**（本卡只提供 profile 侧映射与可重试判定，未改错误响应行为）；
- SQLite 专属路径整块删除（写闸/`BEGIN IMMEDIATE`/PRAGMA/fsguard/sqlite3 备份/`user_version`）→ **W3-7**。

## 5. 风险与注意事项（下传 W3-2）

1. **`base.py` re-export 是过渡态**：下划线符号（`_WRITE_GATE` 等）仍被既有测试直接引用，W3-7 删除 SQLite 路径时需同步清测试。
2. **`verify_startup` 多了一次 `PRAGMA user_version` 读**（启动期，只读、无锁）；PG 分支替换为 `alembic_version` 查询。
3. **PG profile 的 `begin_immediate` 返回 `False`** = 「无需另开事务」，业务调用点按既有「已在事务中」分支继续；W3-2 需用真实 PG 验证该语义（D1 设计 §5.2）。
4. **审计工具基线属另一张设计卡**（`t_d2a082db` / `3908f62`），本卡以 cherry-pick 引入；若该卡后续修工具，需 rebase 对齐。
