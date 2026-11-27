# 冻结的 v1.0 → head SQLite 迁移链（只服务 `--upgrade-source`）

v1.1 W4-6 把 SQLite 从**运行期**彻底退役（`deploy/entrypoint-console.sh` 只接受
`postgresql`，`console/migrations` 0001–0014 只产出 PostgreSQL DDL）。但 G7 要求
「退役 SQLite，但存量可迁」：v1.0 / v1.0.0-GA 的老库必须有一条**可执行**的路升到
head 再导入 PG。本目录就是那条路的数据面：

| 文件 | 内容 |
|---|---|
| `manifest.json` | 17 个 revision（0001→0017：0001–0014 冻结 + 0015/0016/0017 逐条追加）+ SQL 文件 sha256 + 冻结来源 commit + head |
| `ddl/<revision>.sql` | 该 revision 的 SQLite 分支**逐条**语句（`-- @@stmt` 分隔；触发器体里的 `;` 不受影响） |

## 来源与生成方式（不是手写）

```text
冻结来源 : v1.1/w4-6 退役前（ab559ab）的 console/migrations/versions/0001–0014
生成方式 : 在临时目录对该链跑 alembic upgrade，逐 revision 抓取真正执行到 SQLite
           cursor 的语句（SQLAlchemy before_cursor_execute），过滤 alembic 自身的
           alembic_version 记账语句后落盘
基线     : docs/sqlite_legacy/v1_0_baseline.sql（v1.0.0 development baseline，
           25 表，归档自项目 docs/FlashAgent_Console_SQLite_schema_v1.sql）
```

因此这些语句与 W4-6 之前生产上真实跑过的 SQLite 迁移**逐条一致**，包含
`PRAGMA user_version`、审计追加式触发器、JSON `json_valid` CHECK 与
`ALTER TABLE ... ADD COLUMN ... NOT NULL DEFAULT` 回填默认值。

## 谁会用它们

只有 `scripts/migrate_sqlite_to_pg.py --upgrade-source`：

1. 把 `--source` 指向的 SQLite 库**复制**成副本（默认 `<源库>.upgraded.db`）；
2. 按副本的 `alembic_version` 取后续 revision，在**副本**上逐条执行本目录 SQL 并把
   `alembic_version` stamp 到该 revision；
3. 原库全程 `mode=ro` 只读 — 工具在升级前后校验原库 sha256 与 mtime，任一变化即拒绝。

运行期（`entrypoint-console.sh`、`console/`、`runtime/`）**不读本目录**，SQLite 仍
PG-only fail-closed。本目录不是产品代码路径，也不参与软件包发布逻辑。

## 何时需要重新生成

只有在**再次**修改 `console/migrations`（新增 revision）时：`manifest.json` 的
`head_revision` 与 `code_alembic_head()` 不一致时，`--upgrade-source` 会 fail-closed
（`冻结迁移链 head=… 与代码 head=… 不一致`），此时用同样的「alembic upgrade + 抓语句」
方式补一条 `ddl/<新 revision>.sql` 并更新 manifest 的 sha256。
