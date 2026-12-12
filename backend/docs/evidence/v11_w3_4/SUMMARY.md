# v1.1 W3-4 交付摘要 · 备份/恢复/容量/健康检查 PG 化

- **分支**：`v1.1/w3`（基线 W3-3 HEAD `99e99d9`；**未 push、未改 main**）
- **commit**：`c85baf0`（实现：backup/postgres profile/service/0014/drill/tests/OpenAPI）
  + 证据目录 docs commit（本文件所在提交）
- **真实环境**：PostgreSQL **16.16** + `pg_dump`/`pg_restore` **16.16**（`secret/pg.env`，owner 角色）
- **凭据**：DSN 仅进程内组装；`leak_check.py` 扫描 45 个产物 → `password_hits=NONE`

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `console/db/backup.py` | PG 段：`pg_dump -Fc` 备份（`.partial` 临时文件 + 校验后原子改名）、`pg_restore --list` 校验（TOC→表清单/`Format`/`server_version`）、恢复到全新空库（拒源库/非空库、单事务）、`postgres_row_counts`；`BackupResult` + `dialect`/`backup_format`/`server_version` |
| `console/db/dialect/postgres.py` | export/verify/restore 契约落地（去 3 处 `NotImplementedError`）；`capacity()` + 表膨胀估算（`pg_stat_user_tables` ⋈ `pg_class.relpages`，阈值 `FA_PG_BLOAT_WARN_RATIO=0.2`，仅告警） |
| `console/services/backup_service.py` | 全链路走 `StorageProfile`（业务层不判方言）；元数据落 `fa_backups` |
| `0014_backup_metadata` | `fa_backups` + `db_dialect`/`backup_format`/`server_version`（可空 TEXT，方言无关 `op.add_column`） |
| `console/db/models.py`、`console/api/schemas.py`、`docs/contracts/openapi.json` | ORM + `BackupOut` + 契约（+33 行） |
| `scripts/backup_restore_drill.py` | 新增 `--dialect postgres`（临时库建/迁/备份/恢复/对账/DROP） |
| `tests/test_pg_backup.py`（新，14 例） | 桩 11 例（失败不留半截、口令不外泄、TOC 解析、拒绝源库/非空库）+ 真实 PG 3 例 |
| `tests/test_backup.py`、`tests/test_migration_dialects.py` | SQLite 元数据断言；head 断言 → `0014_backup_metadata` |

## 2. 数字（真实执行）

```
PG 备份→恢复演练: 13/13 checks PASS
    pg_dump -Fc 105,288 B · sha256 4bbe5cec… · format=custom · server 16.16
    pg_restore --list: TOC 231 条 · TABLE DATA 36 张 · archive_format CUSTOM
    源库 36 表 / 5 行 / head=0014_backup_metadata → 恢复库 36 表 / 5 行 / head 相同
    逐表行数完全一致；备份后新增用户不在恢复库
PG 基线: 空库 upgrade head 36 表 / 0014 / heads=1；0014 单步往返（down 0013 → 三列消失 → up head → 回来）9/9 步 OK
PG 草案实跑: 96/96 条 0 失败，幂等重跑 96/96 0 失败（新增 3 条 fa_backups ALTER）
结构对账: 表 36=36 · 列 340=340 · 索引 98=98 · 约束 188=188 · drift_free=true（草案 md5 64425e44…）
真实 PG pytest: 41 passed / 0 failed（test_pg_backup.py 14 + test_migration_dialects.py 27）
SQLite 全量回归: 1432 passed / 0 failed / 27 skipped（513.37s，exit=0）
SQLite 演练（过渡期）: 全 PASS（表数/行数/空机器恢复）
耦合审计: business_adapter_hits=0 · product_blocking=157（与 W3-2/W3-3 持平）· hits 409→412（+3 全部 test-scope）
```

## 3. 决策与漂移处理

1. **恢复只允许空库**（PG 无文件级 `.pre-restore` 副本）：拒绝源库/非空库，`--single-transaction
   --exit-on-error` 失败整体回滚；SQLite 的 `.pre-restore` 语义不变。
2. **口令只经 `PGPASSWORD` 环境变量**，异常文本做 `redact_urls` + 口令替换后截尾 8 行（用例覆盖）。
3. **`FA_PG_DUMP_BIN`/`FA_PG_RESTORE_BIN` 支持命令前缀**：开发容器无 PG 客户端 → 演练用
   `scripts/shim/` 转发到测试服务器 postgres 容器（丢 `--host/--port`，走容器内 unix socket
   trust，**口令不出本机**）。生产只需装 `postgresql-client-16`。
4. **演练不用 `bootstrap()`**：ORM JSON 列仍 `Text`（F2 未做），PG 写 `jsonb` 列会
   `DatatypeMismatch`；演练数据改驱动 SQL + `CAST(... AS JSONB)`。F2 完成后可还原。
5. **草案补回 `fa_backups` 三列**（W3-3 曾因无实现删除；0014 落地后同步补回，`structural_diff` 归零）；
   `fa_config_versions.publish_ack_json` 仍无实现，继续不写进草案。
6. **膨胀估算必须 `JOIN pg_class`**：`pg_stat_user_tables` 在 PG16 无 `relpages`，首轮会静默降级
   `null`；已修正并加「死元组>0 必须有 top 表」回归断言。

## 4. 下游须知

- W3-5：`test_pg_backup.py` 的 3 个 `@pytest.mark.pg` 用例无 `pg_dump/pg_restore` 时自动 skip。
- W3-7：SQLite 备份段 + `SQLITE_PROFILE` 三处转发 + `test_backup.py` 5 例 + drill 的 SQLite 分支同批删除。
- 生产：备份账号需 `CONNECT`+读权限；`pg_dump` 与服务器同大版本（16.x）；`FA_BACKUP_DIR` 允许网络盘。
