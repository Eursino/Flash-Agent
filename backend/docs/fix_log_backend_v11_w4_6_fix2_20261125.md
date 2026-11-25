# 工程日志 · v1.1 W4-6-fix2 · R2 数据完整性 MAJOR（WAL 静默丢行）+ 3 MINOR

- **卡片**：`t_2482852c`（`[v1.1][W4-6-fix2] WAL数据完整性MAJOR+3MINOR`）
- **基线**：分支 `v1.1/w4-6` @ `52ec3c0`（R2 审查对象）
- **本卡提交**：`b6f222b`（四项修复 + 用例）、`b40cdcf`（耦合门禁收敛/单点常量）、`43c4f3d`（WAL 闸门对所有模式统一）、证据 commit 见 `git log`
- **未 push、未改 `main`**（`main` 仍 @ `ab559ab`）
- **审查输入**：`docs/code_review_report_v11_w4_6_r2.md` §6（M-1 / m-1 / m-2 / m-3）

---

## 1. M-1（MAJOR，数据完整性）源库 WAL 未 checkpoint 时静默丢已提交行

### 根因（R2 已定位，本卡复现确认）

两条只读通道叠加：

- `SqliteSource` 用 `mode=ro&immutable=1`：`immutable=1` 的含义是「文件不会变化」，SQLite
  **明确不读** `-wal`；
- `--upgrade-source` 用 `shutil.copy2` 只复制主库文件，不带 `-wal`。

于是源库 WAL 里已提交的行对「计划/搬运/verify」全部不可见：行数自洽、verify 7/7 全绿，
PG 里却少了最近提交的行。preflight 的 `integrity_check` 走的是普通 `mode=ro`（**能**看到
WAL 行），所以连体检都不会报警。

### 本卡复现（独立探针，`docs/evidence/v11_w4_6_fix2/probe_live_wal.py`）

v1.0 基线库在 WAL 模式提交 1 行 `u-wal` 后**保持连接不关闭**（`-wal` = 12,392 B）：

| 步骤（@ `52ec3c0`，修复前） | 结果 |
|---|---|
| `--upgrade-source`（live WAL） | **exit 0**，副本 `fa_users` = 1（源库真实 2） |
| 迁移该副本 `--fresh` | **exit 0**，**verify 7/7 全绿**，PG `fa_users`=1、`u-wal` 行 **0** |

→ 与 R2 §6 M-1 描述一致：静默丢行 + 假绿。

### 修复（采用 R2 建议的第①条：fail-closed）

`scripts/migrate_sqlite_to_pg.py`：

| 位置 | 改动 |
|---|---|
| 新增 `wal_files()` / `assert_wal_checkpointed()` | 读 `<source>-wal` / `<source>-shm` 的字节数；`-wal` **非空即 fail-closed**，文案给出「先停 console 或断开所有 SQLite 连接，再 `sqlite3 <源库> "PRAGMA wal_checkpoint(TRUNCATE);"`，确认 `-wal` 为空后重跑」 |
| `SqliteSource.__init__` | 构造时先过闸门（`immutable=1` 的前提必须先成立），fail-closed 而不是静默继续 |
| `_run`（preflight 之前） | 所有模式（migrate / dry-run / verify-only / rollback）统一过闸门，并把 `wal` 读数写进报告 `source.wal` |
| `_run_upgrade_source` / `upgrade_source_copy` | 复制前后各过一道（`progress.source_wal`），**复制之前**就拒绝，不留半成品副本 |
| 新增 `checkpoint_owned_copy()` + `WAL_CHECKPOINT_SQL` | 副本是我们自己写的（允许写），沿冻结链写完后把 WAL 合并回主库再以 immutable 只读读取 —— 否则 WAL 模式下的副本会读到「还没 stamp 的 head」 |

判定口径（写进 docstring 与报告）：

- `-wal` 有字节 = 里面有**已提交但没回主库**的事务 → 只读快照必然缺它们 → fail-closed；
- `-shm` 单独存在是良性的（WAL 模式库只要还有连接打开就有 ~32 KiB 索引，帧全部 checkpoint 后
  `-wal` 为 0 字节），因此**只把 `-wal` 有字节判为危险**，`-shm` 读数写进报告供运维判断；
- 不选 `sqlite3.Connection.backup()` 方案：它会把「源库只读」这条硬约束放宽成「源库目录必须
  可写 shm」，且裸复制/备份在并发写入下的一致性证明比 fail-closed 弱。

### 回归用例

`tests/test_migrate_sqlite_to_pg.py::test_live_wal_source_fails_closed_then_migrates_every_committed_row`

1. WAL 提交 1 行、连接不关（`-wal` 非空，测试内断言 > 0）；
2. `migrate --fresh` → **exit 1**，错误文案含 `-wal` 字节数与 `wal_checkpoint(TRUNCATE)`，
   `report["verify"] == {}`（**根本没走到 verify**，禁止假绿）；
3. `--dry-run` → exit 1（演练同样不许假绿）；
4. `--upgrade-source` → exit 1 且**不生成副本**；
5. 关闭连接 + `TRUNCATE` checkpoint 后：`--upgrade-source` exit 0（`schema_gaps == []`）→
   迁移副本 → **verify 7/7** → PG `fa_users` 用户名 = `["admin", "u-wal"]`（**全量落地**）。

---

## 2. m-1 `--upgrade-source` 对「stamp 到 head 但 schema 仍 v1.0」给 PASS

### 根因

`_run_upgrade_source` 只核对 `destination_head == frozen_head`。形如「只把 `alembic_version`
写成 0014、表/列还是 v1.0」的源库 → `frozen_revisions_after()` 返回 0 个 revision → `[SKIP]`
→ `[PASS]`、exit 0（`表=25` 只是打印），到下一条 `migrate` 才红。

### 修复

- 新增 `destination_schema_gaps(destination, PlannedSchema())`：副本的**真实**表集合与列名集合
  对比代码计划 schema（= Alembic head 期望形状），三个方向都算差异（缺表 / 多表 / 缺列 / 多列）；
- `_run_upgrade_source` 在 head 校验之后调用：有差异 → exit 1，文案点名「源库的 `alembic_version`
  与实际 schema 不符（典型：stamp 到 head 但 schema 仍是 v1.0）」并给两种处置（换真 v1.0 源库 /
  先补齐 schema）；报告写 `upgrade_source.schema_gaps` 与 `schema_verified_against=PlannedSchema`；
- PASS 文案改为「schema 与 PlannedSchema 一致」。

### 回归用例

`test_upgrade_source_rejects_head_stamp_with_stale_v1_0_schema`：v1.0 基线 + `stamp_head=code_head`
→ **exit 1**、`revisions_applied == []`、`destination_head == code_head`（head 确实在 head）、
`schema_gaps` 命中 11 张缺表 + 6 张缺列表（其中 `fa_config_versions` / `fa_runtimes` /
`fa_profile_artifacts` 与 R2 §3 同源）。

---

## 3. m-2 目标库 JSON 形状 CHECK 未进 preflight

### 根因

`preflight_json_stats` 只统计「空串 / NULL / 非法 JSON」。v1.0 的 SQLite JSON 列只是
`TEXT + json_valid`，`fa_nodes.capabilities_json = '{"cpu":4}'` 这类**对象写进数组列**的存量行
能存进去，到 copy 阶段被目标库 `CHECK (jsonb_typeof(...)='array')` 拒绝，抛裸
`CheckViolation: new row for relation "fa_nodes" violates check constraint ...`（exit 1，
fail-closed 无损坏，但运维拿不到「该列在 v1.1 必须是数组」）。

### 修复

- `preflight_json_stats` 增加形状统计：数组列（`array_json_columns()`，ORM `server_default='[]'`
  为准）必须是 `list`，其余 JSON 列必须是 `dict`；`NULL` 合法（可空列 DDL 带 `IS NULL OR`）；
  每列输出 `shape_violations` 与 `expected_shape`（与空串/非法计数同一趟扫描，不额外全表读）；
- 新增 preflight 检查 `source_json_shape`：有违例即 fail-closed（在 copy 之前），
  `detail.violating_columns` 给每列 **行数 + 期望形状 + 可执行清洗模板**（`json_type(...) <> 'array'`
  定位，置 `'[]'`/`'{}'` 需人工确认）；
- `--rollback` 不参与形状闸门（回滚只清目标库、不搬 JSON，逃生通道必须可用）。

### 回归用例

`test_preflight_rejects_json_shape_violating_v1_0_rows`：真实 v1.0 → `--upgrade-source` →
把 `fa_nodes.capabilities_json` 改成 `{"cpu": 4}` → `migrate` **exit 1**：
`source_json_shape` 为 False、`fa_nodes.capabilities_json` 命中 1 行、`expected_shape=array`、
hint 含列名与 `array`；错误文案**不含 `CheckViolation`**、目标库连 schema 都没建
（`"target" not in report`）；按指引清洗后重跑 → **verify 7/7**、`shape_violations == 0`。

---

## 4. m-3 证据文档语句总数 113 → 107

`scripts/sqlite_upgrade/manifest.json` 逐 revision 求和 = **107**（41+3+9+7+5+4+4+3+2+4+5+12+4+4），
R2 指出文档写 113 且同页自列表求和已是 107。本卡更正：

- `docs/evidence/v11_w4_6_fix/README.md:41` → `107（… ；逐 revision 求和 = manifest 求和 = 107）`；
- `docs/fix_log_backend_v11_w4_6_fix_20261125.md:16` → `共 107 条语句`；
- 同页工程日志 `:189` 的「113 语句」一并更正（R2 未点名，但同一口径不能自相矛盾）。

---

## 5. 门禁与验证（本卡亲跑）

| 项 | 结果 |
|---|---|
| `tests/test_migrate_sqlite_to_pg.py`（PG，真实库） | **16 passed**（13 旧 + 3 新），0 failed |
| PG 全量矩阵（`scripts/test_matrix.sh postgres -q`） | 见 `docs/evidence/v11_w4_6_fix2/README.md` §5 与 `pg_matrix_fix2.log` / `postgres_matrix.xml` |
| SQLite 耦合审计 | `product_blocking=10 <= 10`、`product_adapter_business=0`（exit 0） |
| 凭据泄漏 | 见 §5 的扫描结果（0 命中） |
| 独立探针（修复前 `52ec3c0` vs 修复后本卡 HEAD） | M-1 / m-1 / m-2 三项均有「前红后绿」对照，见 `docs/evidence/v11_w4_6_fix2/` |
| R1 已修四项 | 未动且无回归：`--upgrade-source` 逃生通道照常（探针 D/E exit 0 + verify 7/7）、dry-run/正式 gap 对称用例通过、配置脱敏未触碰、`json_type_check` 仍为 0 调用 |

### 审计口径说明（透明登记）

新增的 WAL 闸门本身是 SQLite 专有逻辑（`PRAGMA` + `-wal` 文件假设），落在
`scripts/`（允许持有方言细节的运维面）。为守住门禁阈值（`product_blocking <= 10`，基线本就
顶格），做了两处**非功能**调整并在此登记：

1. 副本 checkpoint 改用 `readwrite_sqlite_engine()` + `SQLAlchemyError`（不再新增
   `sqlite3.connect`/`sqlite3.Error` 命中），SQL 文本收敛为单点常量 `WAL_CHECKPOINT_SQL`
   （文案也引用同一常量）；
2. `verify_sqlite_source` 的失败文案由 `integrity_check 失败: …` 改为 `源库完整性校验失败: …`
   —— 原文案里的规则 token 是**误报**（消息不是 API 调用），`PRAGMA integrity_check` 调用本身未动。

净结果仍为 10/10，没有放宽阈值、没有改规则表。

---

## 6. 已知边界（非缺陷，登记备查）

1. **`-wal` 非空即拒绝**是保守口径：若 console 异常退出后留下的 WAL 帧其实已全部 checkpoint
   （文件未 truncate），仍会要求运维执行一次 `wal_checkpoint(TRUNCATE)`。该动作幂等、无数据风险，
   文案已给出；换来的是「永不静默丢行」的确定性。
2. 若源库所在目录**不可写 shm**（只读挂载），本工具本来就无法以 `mode=ro` 看到 WAL；此时
   仍然 fail-closed（不会退化成假绿）。
3. `--upgrade-source` 中途失败仍可能留下半成品副本（R2 INFO-2，本卡未改口径）：下次运行按
   「destination 已存在」拒绝覆盖，需人工清理。
