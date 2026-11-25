# v1.1 W3-2 交付摘要 · PG profile（引擎/预检/事务/错误映射/upsert/JSON 列）

- 分支：`v1.1/w3`（基线 W3-1 HEAD `2975d96`，基 `main@589940a`；**未 push、未改 main**）
- 真实环境：PostgreSQL **16.16**（`192.168.112.55:5432`），校验库 `flashagent_schema_check` +
  每用例独立 schema `w3_2_test`（结束 `DROP SCHEMA CASCADE`，**不触碰校验库 public**）
- 凭据：全部经 `secret/pg.env` 路径读取，DSN 只进进程环境；产物/日志/异常里 **0 处密码明文**

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `console/db/dialect/postgres.py` | **W3-1 骨架 → 完整实现**：`create_engine`（`pool_size=16/max_overflow=24/pool_timeout=30` 可配、`pool_pre_ping=True`、`application_name=flashagent-console`、`connect_timeout=10`）；`initialize_connection`（连接级 `SET statement_timeout=30s / idle_in_transaction_session_timeout=60s / lock_timeout=10s`，**无 PRAGMA**）；`verify_startup`（连通性 / `server_version_num>=15` / `vector` 扩展 / `alembic_version` = 脚本 head / `pg_is_in_recovery()` / `synchronous_commit=on` / 非 localhost 强制 TLS，任一失败 `PostgresStartupError` fail-closed）；`schema_version`（`alembic_version` 事实源，`user_version=None`）；`health`（PG 字段 + v1.0 字段形状保留）；`capacity`（`pg_database_size` + `pg_statvfs`，**只告警不阻断**）；`json_text`（`->`/`->>`）、`json_type_check`（`jsonb_typeof`）、`greatest`、`insert_statement`（`postgresql.insert`） |
| `console/db/dialect/contracts.py` | 契约新增 3 个双方言等价方法：`json_text` / `json_type_check` / `greatest` |
| `console/db/dialect/sqlite.py` | 同步实现上述 3 个方法（`json_extract` / `json_valid(...)` / 标量 `max()`），**SQLite 行为零变化** |
| `console/db/json.py`（新） | `JSONDoc = JSON().with_variant(JSONB(), "postgresql")` + `json_text()` / `json_type_check()` 的方言分发（业务层不看方言） |
| `console/db/upsert.py`（新） | `upsert_statement()`：双方言 `INSERT ... ON CONFLICT (...) DO UPDATE`（`update(excluded)` 可选） |
| `console/db/retry.py`（新） | `run_with_retry()`：仅对 profile 判定可重试的异常（PG `40001/40P01`）指数退避，默认上限 **3 次**，其余异常原样抛出 |
| `console/services/telemetry_service.py` | 修 PG 实缺陷：`func.max(a, b)`（PG 无二参 `max`）→ `profile.greatest(...)`（SQLite 仍渲染 `max()`，SQL 与 v1.0 一致） |
| `tests/test_pg_profile.py`（新，22 例） | 真实 PG 用例：引擎/池/`pg_stat_activity`、连接 SET、预检 7 条 fail-closed、JSONB+`jsonb_typeof` CHECK、alembic 迁移往返（identity/jsonb/CHECK/版本表）、12 并发 upsert、真实 40001/57014/连接失败映射与重试上限、`/ready` HTTP 形状、凭据零泄漏 |
| `tests/test_dialect_registry.py` | W3-1 骨架断言更新（`NotImplementedError` → 真实引擎；`begin_immediate/try_begin_immediate` → `True`，理由见下）；新增 3 个 SQLite 侧等价性用例 |
| `pyproject.toml` | `markers`：`pg` / `sqlite_only` / `pg_only`（设计 §9.1 方言矩阵） |

## 2. 关键语义裁决（评审关注点）

1. **`begin_immediate()` / `try_begin_immediate()` 在 PG 返回 `True`**（W3-1 骨架返回 `False`）。
   调用语义是「我现在可以直接写吗？」——SQLite 返回 False 表示抢锁失败；PG 无锁可抢。
   若继续返回 False，`console/api/middleware._touch_last_seen` 会**永远跳过**会话活跃时间写入。
   写闸能力位仍是 `supports_write_gate=False`，`holds_write_gate()` 仍返回 False（`config_service`
   的「已持闸就地创建」分支不被误触发）。
2. **PG 启动预检对「迁移未就绪」默认 fail-closed**（PG 部署由 `migrate_and_bootstrap` 先迁移）；
   迁移工具/演练可设 `FA_PG_ALLOW_MIGRATIONS_PENDING=1` 放行并只记 WARNING。
3. **TLS**：非 localhost 无 `sslmode=require|verify-ca|verify-full` → 拒绝启动；
   测试环境逃生阀 `FA_ALLOW_INSECURE_PG=1`（本次校验库是内网明文，故用例显式打开并记 WARNING）。
4. **容量不做写前阻断**（与 SQLite 相反）：`capacity()["writable"]` 恒 True、`guard="warning-only"`，
   真实磁盘满由服务器 `53100` → 507 兜底（设计 §8/§5.6）。
5. **`/ready` 无需改路由**：路由自 W3-1 起已是 profile 驱动；本卡让 `profile.health()` /
   `capacity()` 在 PG 下可用即达成「返回 PG 字段 + 兼容既有形状」，并有 HTTP 级用例证据。

## 3. 数字（真实执行，非估算）

### 3.1 真实 PostgreSQL 用例（`FA_TEST_PG_URL` → `flashagent_schema_check`）

```
tests/test_pg_profile.py: 22 passed / 0 failed   （连续 3 次：2.92s / 2.53s / 3.28s 稳定；
                                                  末次含 alembic 往返用例：22 passed / 2.79s）
```
覆盖的真实观测：`server_version_num=160016`、`extensions=vector 0.8.7`、`statement_timeout=30s`、
`lock_timeout=10s`、`application_name=flashagent-console`（`pg_stat_activity` 实读）、
`jsonb` 列 + `CHECK jsonb_typeof(...)` 拒绝数组/标量（SQLSTATE **23514**）、
12 并发 upsert → 1 行 / `sample_count=12` / `greatest` 语义 `ttft=111`、
真实 **40001**（REPEATABLE READ 并发写）与 **57014**（`statement_timeout`）、重试上限 3 次 / 退避 2 次、
**alembic 往返**（临时脚本目录：`upgrade head` 建 identity+jsonb+CHECK 表、`alembic_version=w32_slice`、
upsert 收敛、`downgrade base` 后表与版本行均为 0）。

### 3.2 SQLite 过渡期回归（全量）

```
1418 tests collected → 1395 passed / 0 failed / 23 skipped （526.45s）
```
- 23 skipped = 22 个 `@pytest.mark.pg` 用例（无 `FA_TEST_PG_URL`）+ 1 个既有 `test_fs_guard` 跳过；
- W3-1 基线 1393 passed/1 skipped → 本卡 **+2 passed**（新增 SQLite 侧等价性用例），**0 新增失败**。

### 3.3 审计门禁

```
[audit] OK business_adapter=0 <= 0        # scripts/audit/audit_sqlite_coupling.py --max-business-adapter 0
product_hits 215 → 220 ; product_blocking 153 → 157 ; product_adapter 49 → 50
```
增量全部落在**方言层**（设计 §4.1 允许的承载点），明细：
```
console/db/dialect/postgres.py: blocking +2 / adapter +1   # "user_version": None / "journal_mode": None 兼容字段
console/db/dialect/sqlite.py:   blocking +2                # json_extract / json_valid 的字面量（新方法）
```
业务层（`console/api|services|control|runtime`）adapter 命中维持 **0**。

## 4. 未纳入本卡（下传风险，已在卡内评论登记）

- **W3-4（备份/容量）**：`export_backup/verify_backup/restore_backup` 仍显式 `NotImplementedError`
  （`pg_dump/pg_restore` 未落地）；`console/api/deps.py` 的写前空间预检仍直接调
  `storage.assert_engine_storage`（PG 下读的是 cwd 磁盘，不阻断但口径错误），应改 `profile.assert_capacity`。
- **W3-3（迁移双方言）**：`alembic upgrade head` 在 PG 上尚未可跑（0013 迁移仍含 SQLite 原生 DDL），
  本卡的最小切片是「独立 schema 内建表（含 identity/jsonb/CHECK）+ 临时 alembic 脚本目录
  upgrade/downgrade 往返 + `alembic_version` 就绪判定」，未冒充「全量 25 表 PG 迁移已绿」。
- `53100`/`53300`/`57P03` 的**端到端**触发需要服务器级故障注入（磁盘满/连接数耗尽/启动中），
  本卡用真实 SQLSTATE 载体验证映射与重试边界，未伪造服务器故障。

## 5. 复现命令

```bash
# 全量 SQLite 回归（无 FA_TEST_PG_URL）
PYTHONPATH=$PWD .venv/bin/python -m pytest -o addopts="" -q

# 真实 PG 用例（DSN 从 secret/pg.env 组装，不回显）
FA_TEST_PG_URL='postgresql+psycopg://<user>:<pass>@192.168.112.55:5432/flashagent_schema_check?sslmode=disable' \
FA_ALLOW_INSECURE_PG=1 PYTHONPATH=$PWD .venv/bin/python -m pytest -o addopts="" tests/test_pg_profile.py -q

# 审计门禁
PYTHONPATH=$PWD .venv/bin/python scripts/audit/audit_sqlite_coupling.py --max-business-adapter 0
```
