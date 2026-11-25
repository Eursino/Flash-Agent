# v1.1 W3-4：备份 / 恢复 / 容量 / 健康检查 PG 化 — 证据报告

- **卡片**：kanban `t_3801b2ec`（[v1.1][W3-4] 备份/恢复/容量/健康 PG 化）
- **分支**：`v1.1/w3`（基线 = W3-3 HEAD `99e99d9`；**未 push、未改 main**）
- **实现 commit**：`c85baf0`（另有本证据目录的 docs commit，见 git log）
- **设计依据**：`docs/design/v1.1/01_postgresql_migration.md` §5.6（备份/容量/运维）、
  §5.7（健康检查）、§8（部署配置）、§9.2/§9.3（测试分类与新增用例）
- **真实环境**：PostgreSQL **16.16**（`secret/pg.env`，owner 角色，`rolcreatedb`）；
  `pg_dump`/`pg_restore` **16.16**（Debian 16.16-1.pgdg12+1）
- **凭据纪律**：DSN 只在进程内组装（`secret/pg.env` → 环境变量）；本目录全部产物
  经 `scripts/leak_check.py` 扫描 3 个口令值 → `password_hits=NONE`。

---

## 1. 结论（一句话）

`console/db/backup.py` 的 PG 路径已从「NotImplementedError 骨架」变成**真实可用**：
`pg_dump -Fc` 备份 + `pg_restore --list` 校验 + `pg_restore` 恢复到全新空库，并在真实
PG 16.16 上跑通 **13/13** 项演练检查（36 表 / 5 行，恢复后逐表行数与 alembic head 完全
一致）；备份元数据（`db_dialect`/`backup_format`/`server_version`）由 0014 迁移 + ORM
落 `fa_backups`；容量快照新增 `pg_database_size` 之外的**表膨胀估算**；`/ready` 的
`database` 块保持 v1.0 字段形状（PG 下值 `None`）+ PG 字段。

## 2. 实现

| 文件 | 变更 |
|---|---|
| `console/db/backup.py` | 新增 PG 段：`create_postgres_backup`（`pg_dump --format=custom --no-owner --no-privileges --no-password`）、`verify_postgres_backup`（`pg_restore --list` TOC 解析：表清单 / `Format` / `Dumped from database version`）、`restore_postgres_backup`（`--single-transaction --exit-on-error`）、`postgres_row_counts`；`BackupResult` 增加 `dialect`/`backup_format`/`server_version`（默认 SQLite，向后兼容）。SQLite 段**逐字节未改**。 |
| `console/db/dialect/postgres.py` | `export_backup`/`verify_backup`/`restore_backup` 契约落地（删除 3 处 `NotImplementedError`）；`capacity()` 增加 `bloat`（`pg_stat_user_tables` 死元组占比 + `pg_class.relpages` 折算可回收字节）、`dead_tuple_ratio`、`bloat_warning`、`top_bloat_tables`，阈值 `FA_PG_BLOAT_WARN_RATIO`（默认 0.2），**仅告警不阻断**。 |
| `console/services/backup_service.py` | 三条路径全部走 `StorageProfile` 契约（业务层不判方言）；`fa_backups` 写三列元数据；`verify/restore` 用会话绑定连接的 profile。 |
| `console/migrations/versions/0014_backup_metadata.py` | `fa_backups` 新增 `db_dialect`/`backup_format`/`server_version`（可空 TEXT，纯 `op.add_column`，方言无关）；`downgrade` 逐列 drop。 |
| `console/db/models.py` / `console/api/schemas.py` | `Backup` ORM 三列 + `BackupOut` 三字段（OpenAPI 契约已重导出：`docs/contracts/openapi.json`，+33 行）。 |
| `scripts/backup_restore_drill.py` | 新增 `--dialect postgres` / `--pg-url`：建两个临时库（源 + 空目标）→ 迁移 head → 造数据 → 备份 → 校验 → 恢复到空库 → 逐表行数/head 对账 → DROP（`WITH (FORCE)`）。SQLite 路径行为不变。 |
| `tests/test_pg_backup.py`（新，14 例） | 桩口径 11 例（TOC 解析、缺/空/坏归档 fail-closed、`pg_dump` 非 0 退出不留半截文件、**口令不进异常文本**、`BackupResult` 元数据、拒绝源库/非 SQLite 目标）+ 真实 PG 3 例（端到端演练、拒绝非空库、容量/`/ready` 形状）。 |
| `tests/test_backup.py` / `tests/test_migration_dialects.py` | SQLite 服务路径断言 `db_dialect='sqlite'`/`backup_format='sqlite'`；迁移 head 断言 → `0014_backup_metadata`（含真实 PG fresh install 断言）。 |

### 2.1 关键安全约束（PG 侧）

1. **口令只经 `PGPASSWORD` 环境变量**传给子进程；argv 里只有 `--host/--port/--username/--dbname`。
   失败信息经 `redact_urls()` + 口令字面量替换后截取末 8 行（`test_create_pg_backup_failure_leaves_no_partial_and_hides_password` 用「把口令回显到 stderr」的桩验证）。
2. **失败不产生半截产物**：先写同目录 `.partial-*`，`pg_restore --list` 校验通过后
   `os.replace()` 原子改名；`pg_dump` 非 0 / 超时 / 校验失败都 `unlink`（3 个用例覆盖）。
3. **恢复只允许空库**：目标库必须已存在且 `public` 下**没有任何 `fa_` 表**，且不得等于源库；
   `--single-transaction --exit-on-error` 保证失败整体回滚。PG 没有文件级 `.pre-restore`
   副本可退，因此用「拒绝覆盖」代替（SQLite 侧的 `.pre-restore` 语义保留不变）。
4. `--no-password`：非交互，缺口令直接失败（不会挂起等输入）。

### 2.2 可配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `FA_PG_DUMP_BIN` | `pg_dump` | 可执行文件**或命令前缀**（`shlex` 切分）。开发容器无 PG 客户端时用 `ssh … docker exec -i <pg容器> pg_dump` 转发，见 `scripts/shim/` |
| `FA_PG_RESTORE_BIN` | `pg_restore` | 同上 |
| `FA_PG_BACKUP_TIMEOUT_SECONDS` | `900` | 备份/恢复子进程超时（防线程被拖死） |
| `FA_PG_BLOAT_WARN_RATIO` | `0.2` | 表膨胀告警线（死元组占比），仅告警 |
| `FA_MIN_FREE_DISK_BYTES/MB` | v1.0 原值 | PG 下转为**告警线**（不阻断写入，`53100` 才 507） |

## 3. 证据清单（本目录）

| 文件 | 内容 |
|---|---|
| `pg_drill.json` / `pg_drill.log` | **真实 PG 备份→校验→恢复演练**：13/13 PASS，临时库 `fa_drill_src_*`/`fa_drill_dst_*`（结束已 DROP） |
| `baseline_head.json` / `baseline_head.log` | 空库 `alembic upgrade head`：36 表 / `0014_backup_metadata` / heads=1；**0014 单步往返**（`downgrade 0013` → 三列消失 → `upgrade head` → 回来）；凭据 0 命中 |
| `draft_apply.json` / `draft_apply.log` / `draft_apply_rerun.json` / `…_rerun.log` | PG 草案实跑 **96/96 条 0 失败**，同库幂等重跑 **96/96 0 失败**（含 0014 的 3 条 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`） |
| `structural_diff.json` / `structural_diff.log` | 迁移产物 vs 草案：表 36=36、列 **340=340**、索引 98=98、约束 188=188 → `drift_free=true` |
| `pg_tests.log` | 真实 PG pytest：`tests/test_pg_backup.py` + `tests/test_migration_dialects.py` **41 passed / 0 failed** |
| `sqlite_drill.log` | SQLite 演练（过渡期路径）全 PASS，表数/行数一致 |
| `sqlite_regression.log` / `sqlite_regression_junit.xml` | SQLite 全量回归 **见 §4** |
| `audit_coupling.json` | 耦合审计：`business_adapter_hits=0`，`product_blocking=157`（与 W3-2/W3-3 持平） |
| `leak_check.json` | 凭据零泄漏自检（`password_hits=NONE`） |
| `scripts/` | 可复现脚本：`w34_baseline.py`、`apply_draft.py`、`structural_diff.py`、`leak_check.py`、`pg_common.py`、`shim/pg_dump`、`shim/pg_restore` |

### 3.1 演练关键数字（`pg_drill.json`）

```
备份：pg_dump -Fc  105,288 B  sha256 4bbe5cec4a24…  format=custom  server=16.16
校验：pg_restore --list  TOC 231 条  TABLE DATA 36 张  archive_format=CUSTOM
基线：36 表 / 5 行 / alembic_head=0014_backup_metadata
容量：database_bytes=9,911,319  dead_tuple_ratio=0.9286  bloat_warning=true  guard=warning-only
恢复：目标库 fa_drill_dst_* → 36 表 / rows 5 / head=0014_backup_metadata
对账：逐表行数与备份时点完全一致；备份后新增用户不在恢复库里
健康：storage_profile=postgresql table_count=36 alembic_head=0014_backup_metadata
```

> 说明：`dead_tuple_ratio=0.9286` 是「近乎空库」的真实读数——分母几乎只剩
> `alembic_version`（14 次版本推进 → 15 个死元组 / 16 个元组），`top_bloat_tables`
> 里就是它。这正是该估算要暴露的现象（阈值可调），不是误报逻辑。

## 4. SQLite 全量回归（过渡期基线）

```
1432 passed / 0 failed / 27 skipped  513.37s  exit=0
```

见 `sqlite_regression.log` / `sqlite_regression_junit.xml`（含本卡新增的
`tests/test_pg_backup.py` 11 个桩用例；3 个真实 PG 用例在此矩阵中 skip，符合 §9.1
「跨方言矩阵」口径）。首轮跑出 1 条 `test_openapi_contract_sync` 失败：项目级副本
`/opt/data/projects/flash-agent/docs/contracts/openapi.json` 未同步 `BackupOut` 新字段；
重导出后该用例 2 passed，复跑全量 0 failed。

## 5. 决策与偏差（逐条说明，避免静默漂移）

1. **`pg_restore --list` 走 stdin**：`pg_restore --list <file>` 与 `--list` + stdin 等价，
   后者让「命令前缀转发」（`ssh … docker exec -i`）无需把本地归档路径传给远端。
2. **`--pg-url` / `FA_PG_DUMP_BIN` 前缀**：本机（Hermes 开发容器）**没有** PG 客户端
   二进制，glibc 也不兼容把容器内二进制拷出来跑。演练用 `scripts/shim/{pg_dump,pg_restore}`
   转发到测试服务器的 postgres 容器执行：**丢掉 `--host/--port`**（容器内 unix socket，
   镜像 `pg_hba` 对 local 是 trust），因此**口令不出本机**；产物/证据里没有任何凭据。
   **生产部署不需要 shim**：装上 `postgresql-client-16` 即可，默认 `pg_dump`。
3. **演练数据不用 `bootstrap()`**：ORM 的 JSON 列仍是 `Text`（F2「ORM 双方言卡」未做），
   PG 上把 `Text` 写进 `jsonb` 列会被服务器拒绝（`DatatypeMismatch`，首轮演练实测）。
   本卡不越界改 ORM 映射，演练数据用驱动 SQL + `CAST(... AS JSONB)` 写入。
   → *下游*：F2 卡完成后可把演练恢复成 `bootstrap()` 全量数据。
4. **草案 `fa_backups` 三列补回**：W3-3 因「迁移/ORM 均无实现」把 3 列从 PG 草案删除；
   本卡已落地迁移 0014 + ORM，**草案同步补回**（`docs/schema_postgres_v1.1.sql`，A2 段
   3 条 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`，md5 见 §6），`structural_diff` 归零。
   `fa_config_versions.publish_ack_json` 仍无实现，继续不写进草案。
5. **膨胀估算用 `pg_class.relpages`**：`pg_stat_user_tables` 在 PG16 **没有** `relpages`
   列（早期写法会 `UndefinedColumn` 并被降级成 `null`，本卡首轮演练就踩到）。改为
   `JOIN pg_class ON oid = relid`，并加了「死元组 > 0 时必须有 top 表清单」的回归断言。
6. **备份元数据列不做 NOT NULL/DEFAULT**：历史备份记录（W2 之前的 SQLite 记录）无法回填，
   留 `NULL` 表示「旧记录，格式未知」；新记录一律写满。

## 6. 下游须知

- **W3-5（CI 矩阵）**：本卡新增 `tests/test_pg_backup.py` 的 3 个 `@pytest.mark.pg` 用例
  需要 `pg_dump`/`pg_restore` 才跑（否则 `skip`，理由带 `--version` 检查）；SQLite 矩阵
  里它们自动跳过，不影响 `-m "not pg_only"`。
- **W3-7（移除 SQLite 备份路径）**：`console/db/backup.py` 的 SQLite 段与
  `SQLITE_PROFILE.export/verify/restore_backup` 三处转发、`sqlite_only` 的
  `tests/test_backup.py` 5 例、`scripts/backup_restore_drill.py` 的 SQLite 分支是**同一批**
  删除项；PG 侧 API 不依赖它们。
- **生产运维**：备份账号需 `CONNECT` + 目标库读权限（`flashagent_backup`）；`FA_BACKUP_DIR`
  允许网络盘（v1.0 已允许）；`pg_dump` 必须与服务器**同大版本或更高**（16.x）。
  恢复演练建议在测试服务器按 `--dialect postgres` 每月跑一次，报告落 evidence 目录。
