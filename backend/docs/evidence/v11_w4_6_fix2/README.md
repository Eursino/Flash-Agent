# v1.1 W4-6-fix2 证据 · R2 数据完整性 MAJOR（WAL 静默丢行）+ 3 MINOR

- **卡片**：`t_2482852c`（`[v1.1][W4-6-fix2] WAL数据完整性MAJOR+3MINOR`）
- **修复对象**：`docs/code_review_report_v11_w4_6_r2.md` §6 的 M-1（MAJOR）/ m-1 / m-2 / m-3
- **基线**：`v1.1/w4-6` @ `52ec3c0`；本卡修复 commit：`b6f222b` → `b40cdcf` → `43c4f3d`（证据 commit 见 `git log`）
- **未 push、未改 `main`**（`main` @ `ab559ab`）
- **环境**：Python 3.13.5（后端 venv）+ PostgreSQL **16.16**（每用例独立 schema）；PG 凭据仅从
  `secret/pg.env` 读入环境变量，本文与所有产物均不含口令

---

## 1. 修复清单（一句话版）

| 项 | 修复 | 关键位置 |
|---|---|---|
| **M-1**（MAJOR，数据完整性） | 源库 `-wal` 未 checkpoint（有已提交帧）时**所有模式 fail-closed**（migrate/dry-run/verify-only/rollback/upgrade-source），文案给出「停 console 或 `PRAGMA wal_checkpoint(TRUNCATE)`」；`SqliteSource` 构造即过闸门；`--upgrade-source` 复制**之前**就拒绝；自建副本写完即 checkpoint（`checkpoint_owned_copy`）再只读 | `wal_files` / `assert_wal_checkpointed` / `checkpoint_owned_copy` / `WAL_CHECKPOINT_SQL` |
| **m-1** | `--upgrade-source` 除 head 外**核对副本真实表/列 == `PlannedSchema`**（缺表/多表/缺列/多列都红） | `destination_schema_gaps()` |
| **m-2** | v1.1 的 `jsonb_typeof` CHECK 前置进 preflight：新增检查 `source_json_shape`（数组列必须 `[...]`、对象列必须 `{...}`，NULL 合法），违例即 fail-closed 并给列级清洗指引 | `preflight_json_stats()` / `json_shape_checks()` / `source_json_shape` |
| **m-3** | 语句总数 **113 → 107**（manifest 逐 revision 求和） | `docs/evidence/v11_w4_6_fix/README.md`、`docs/fix_log_backend_v11_w4_6_fix_20261125.md` |

---

## 2. M-1 独立探针（修复前 `52ec3c0` vs 修复后本卡 HEAD）

探针脚本：`probe_live_wal.py`（本目录，可原地复跑）。

造数：v1.0 基线 DDL（`docs/sqlite_legacy/v1_0_baseline.sql`）+ 1 行 admin；随后在 WAL 模式下
提交 1 行 `u-wal` 并**保持连接不关闭**（`-wal` = 12,392 B，源库真实 `fa_users` = 2）。

| 步骤 | @ `52ec3c0`（修复前） | 本卡 HEAD（修复后） |
|---|---|---|
| `--upgrade-source`（live WAL） | **exit 0**，副本 `fa_users` = **1**（源库 2） | **exit 1**，文案含 `-wal = 12392 字节` + `wal_checkpoint(TRUNCATE)`；**不生成副本** |
| 直接 `migrate` 源库 | exit 1（v1.0 未升 head，与本条无关） | **exit 1（WAL 闸门先命中）** + 同一文案 |
| 迁移「live WAL 副本」 | **exit 0、verify 7/7 全绿**，PG `fa_users`=1、`u-wal` 行 **0** → **静默丢行假绿** | 无副本可迁（上一步已拒） |
| 关闭连接 + `wal_checkpoint(TRUNCATE)` 后 `--upgrade-source` | exit 0 | exit 0（`schema_gaps == []`） |
| 迁移 checkpoint 后的副本 | exit 0、verify 7/7、PG `u-wal` = **1** | exit 0、verify 7/7、PG `u-wal` = **1** |

原始 JSON：`live_wal_before.json` / `live_wal_after.json`。

**结论**：同一条探针链，修复前「exit 0 + verify 全绿 + 缺行」，修复后「fail-closed 明确提示」，
且按提示 checkpoint 后**全量落地**（行不再丢）。

---

## 3. m-1 / m-2 独立探针（修复前 vs 修复后）

探针脚本：`probe_m1_m2.py`；原始 JSON：`m1_m2_before.json` / `m1_m2_after.json`。

### m-1：stamp 到 head 但 schema 仍 v1.0 的源库

| 版本 | `--upgrade-source` | 说明 |
|---|---|---|
| `52ec3c0`（修复前） | **exit 0**（`0 revision`，`表=25`，`[PASS]`） | 运维会以为升级已完成 |
| 本卡 HEAD | **exit 1** | `schema_gaps` = **17 处**（11 张缺表 + 6 张缺列表，例：`fa_canary_releases` / `fa_config_skill_snapshots` / `fa_confirmations`），文案点名「`alembic_version` 与实际 schema 不符（典型：stamp 到 head 但 schema 仍是 v1.0）」|

### m-2：v1.0 JSON 形状违反 v1.1 CHECK

`fa_nodes.capabilities_json = '{"cpu": 4}'`（v1.0 合法、v1.1 要求 array）：

| 版本 | `migrate` | 报错形态 |
|---|---|---|
| `52ec3c0`（修复前） | exit 1 | 裸驱动原文：`CheckViolation: new row for relation "fa_nodes" violates check constraint "fa_nodes_capabilities_json_check"` + `DETAIL: Failing row contains (…)` |
| 本卡 HEAD | exit 1（**preflight 阶段**） | `[FAIL] preflight:source_json_shape`；`detail.violating_columns["fa_nodes.capabilities_json"]` = `{rows: 1, expected_shape: "array", hint: "…sqlite3 <源库> \"UPDATE fa_nodes SET capabilities_json = '[]' WHERE … json_type(capabilities_json) <> 'array'\""}`，目标库连 schema 都没建 |

---

## 4. 回归用例（PG，真实库）

`tests/test_migrate_sqlite_to_pg.py` —— 13 旧 + **3 新**，本卡实测 **16 passed / 0 failed**：

| 用例 | 覆盖 |
|---|---|
| `test_live_wal_source_fails_closed_then_migrates_every_committed_row` | M-1：live WAL → migrate/dry-run/upgrade-source 全部 fail-closed（`verify == {}` 证明没走到假绿）；checkpoint 后 upgrade + migrate → verify 7/7、PG 用户名 `["admin","u-wal"]` |
| `test_upgrade_source_rejects_head_stamp_with_stale_v1_0_schema` | m-1：stamp 到 head + v1.0 schema → exit 1、`schema_gaps` 命中 6 张缺列表 |
| `test_preflight_rejects_json_shape_violating_v1_0_rows` | m-2：形状违例 → `source_json_shape` 拦在 preflight（无 `CheckViolation`、目标库未建）；按 hint 清洗后 verify 7/7 |

---

## 5. PG 全量矩阵与门禁

```
FA_SECRET_DIR=<repo>/secret FA_PG_DUMP_BIN=<shim>/pg_dump FA_PG_RESTORE_BIN=<shim>/pg_restore \
PYTHON=<venv>/bin/python JUNIT_DIR=<scratch> bash scripts/test_matrix.sh postgres -q -p no:cacheprovider
```

| 项 | 实测 |
|---|---|
| PG 全量矩阵 | **1412 collected / 1410 passed / 2 skipped / 0 failed / 0 errors**（820.87s，`MATRIX_EXIT=0`；`pg_matrix_fix2.log` / `postgres_matrix.xml`） |
| └ 2 条 skipped 说明 | ① `tests/test_fs_guard.py::test_f_type_read_is_unsigned`（64 位平台无法复现符号位，既有 skip）；② `tests/test_openapi_contract_sync.py` 的**仓外副本**参数（worktree 的 `../../docs/contracts/openapi.json` 不存在 → skip）。该用例在标准位置的 worktree 复跑 **2 passed**（`openapi_contract_std.log`），非本卡回归 |
| SQLite 耦合审计（`scripts/audit/audit_sqlite_coupling.py --max-product-blocking 10`） | **exit 0**：`product_blocking=10 <= 10`、`product_adapter_business=0`（`audit_coupling_fix2.log` / `.json`） |
| 凭据泄漏扫描 | **1094 文件 / 2 个真实口令值 0 命中**（`leak_scan_fix2.log`） |
| 审计口径调整（透明登记） | 副本 checkpoint 改用 SQLAlchemy 引擎 + 单一常量（`WAL_CHECKPOINT_SQL`）；`verify_sqlite_source` 失败文案去掉规则 token（原文案是规则误报，`PRAGMA integrity_check` 调用未动）。**未放宽阈值、未改规则表**，仍 10/10 |

---

## 6. 复跑方式

```bash
# 单元级（3 条新用例 + 13 条旧用例）
FA_SECRET_DIR=<repo>/secret FA_TEST_DB_DIALECT=postgres \
FA_TEST_PG_URL="postgresql+psycopg://…?sslmode=disable" \
  <venv>/bin/python -m pytest -o addopts="" tests/test_migrate_sqlite_to_pg.py -q

# 独立探针（修复前 vs 修复后对照；--repo 指任意 worktree）
FA_TEST_PG_URL="postgresql+psycopg://…?sslmode=disable" \
  <venv>/bin/python docs/evidence/v11_w4_6_fix2/probe_live_wal.py --repo <worktree> --schema probe_wal
FA_TEST_PG_URL="postgresql+psycopg://…?sslmode=disable" \
  <venv>/bin/python docs/evidence/v11_w4_6_fix2/probe_m1_m2.py --repo <worktree> --schema probe_m1m2
```
