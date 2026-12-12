# v1.1 W3-3 交付摘要 · 迁移双方言化（0001–0013）+ PG 基线对账

- **分支**：`v1.1/w3`（基线 W3-2 HEAD `e3ce48c`；**未 push、未改 main**）
- **commit**：`badb8ff`（0001–0006 迁移双方言 + 首版证据）+ 同分支后续提交（0007–0011 PG 分支、`tests/test_migration_dialects.py` 27 例、本证据定稿）
- **真实环境**：PostgreSQL **16.16**（`secret/pg.env`，owner 角色）
  - `flashagent_mig_check` = 迁移产物（alembic head 结构，36 表）
  - `flashagent_schema_check` = 修正后草案基线（37 表，含可选 `fa_shared_memory`）
- **凭据**：DSN 仅在进程内组装；`leak_check.py` 扫描 31 个产物 → `password_hits=NONE`

## 1. 交付内容

| 文件 | 变更 |
|---|---|
| `console/migrations/versions/0001_initial.py` | 新增 `_DDL_POSTGRES`（25 表 + 15 索引）：JSONB+`jsonb_typeof`、`IDENTITY`、`BYTEA`、`DOUBLE PRECISION`、`uq_users_username_lower`；`upgrade/downgrade` 按方言分流，PG 不写 `user_version` |
| `0002–0011`（10 个迁移） | 各加 `_PG_UPGRADE`/`_PG_DOWNGRADE` + `dialect == "postgresql"` 早返回；**SQLite 分支语句逐字节未改**。0004 的追加式审计改 PL/pgSQL 函数 + 2 触发器（避免 PG 静默丢失 SEC-009）；0011 保留部分唯一索引 |
| `0012` / `0013` | 已是双方言（W1-1/W2-2），零改动 |
| `console/migrations/env.py` | 连接参数按方言分流：SQLite 保留 `check_same_thread`/`timeout` + PRAGMA 连接事件；PG 只给 `connect_timeout`（否则 psycopg 拒绝非法选项，PG fresh install 起不来） |
| `tests/test_migration_dialects.py`（新，27 例） | 静态：每个迁移都有 PG 分支且 PG 分支不含 `PRAGMA`/`json_valid`/`AUTOINCREMENT`/`BLOB`/`COLLATE NOCASE`、单 head、SQLite 分支仍在；真实 PG：临时库 fresh install → 36 表/关键类型与索引/触发器 → `downgrade base` 干净 → 再 upgrade |
| `docs/evidence/v11_w3_3/` | report.md + SUMMARY.md + 6 个 JSON/日志 + 6 个可复现探针脚本 |

## 2. 数字（真实执行）

```
PG fresh install（空库 → head → base → head → 单步往返）: 10/10 步 OK
    upgrade 1.70s / downgrade base 1.59s / upgrade again 1.71s
    36 表 · alembic_version=0013_config_skill_ack · heads=1
草案实跑 docs/schema_postgres_v1.1.sql: 93 条语句 0 失败（37 表 / 34+2 索引 / 14 ALTER / 1 函数 / 2 触发器），同库幂等重跑 93/93
结构对账（迁移产物 vs 草案 core）: 表 36=36 · 列 337=337 · 索引 98=98 · 约束 188=188 · drift_free=true
语义探针: 11/11（lower 唯一 / JSONB CHECK / IDENTITY / BYTEA / 部分唯一 / 审计触发器 / ack 列）
新增测试: tests/test_migration_dialects.py 27 passed（含真实 PG 往返）
SQLite 全量回归: 1421 passed / 0 failed / 24 skipped（512.77s，exit=0）
审计门禁: business_adapter=0；产品 blocking 157 / hits 220 与 W3-2 持平（+4 全部为新测试 test-scope）
```

## 3. 决策与漂移处理

1. **草案 F3 的 4 个「设计预留」列已删除**（`fa_backups.db_dialect/backup_format/server_version`、
   `fa_config_versions.publish_ack_json`）：迁移/ORM/设计文档均无实现，保留即永久漂移；
   v1.1 W4 备份适配时补迁移 + ORM。草案仍在根 `docs/`（**不在 git 仓库内**），
   修改记录在本目录 report.md §2.2（md5 `29852a23…` → `3265e97a…`）。
2. **草案 A2 段补 PG 审计触发器**：与 0004 迁移 PG 分支逐字一致，SEC-009 语义在 PG 不再缺失。
3. **PG 不复刻 `fa_confirmations UNIQUE(id)`**（与主键重复，G5-prep F5）。

## 4. 下游须知

- 本卡**未做**：`console/db/models.py` 的 JSON 列切 `JSONDoc`（F2，属 ORM 双方言卡）；
  PG 备份列 + `pg_dump` 工具（W4）。ORM 仍按 `Text` 声明，但 PG 实际列已是 `jsonb`。
- 校验库 `flashagent_schema_check`（草案基线）与 `flashagent_mig_check`（迁移 head）均可直接复用。
