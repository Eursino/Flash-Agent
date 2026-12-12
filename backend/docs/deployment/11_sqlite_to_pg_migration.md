# 11 · 存量 SQLite 库迁移到 PostgreSQL（v1.1 上线前置）

v1.0 的 Console 用 SQLite 单文件库；v1.1 起 **PostgreSQL 16 + pgvector 是唯一引擎**，
SQLite 运行时已退役（`FA_DATABASE_URL` 只接受 `postgresql`，`sqlite*` 在 entrypoint
直接 `exit 2`）。存量数据必须用**离线工具**搬一次，本文是该动作的唯一运维口径。

- 工具：`scripts/migrate_sqlite_to_pg.py`（只读源库；写目标库；不 import 产品运行时代码路径）
- 目标库：PostgreSQL ≥ 15（发布基线 16）+ `vector` 扩展，schema 与代码 head 一致
- 源库：v1.0 / v1.0.0-GA 形态的 SQLite 文件（含 WAL 边车 `-wal`/`-shm`）

> 凭据纪律：本文所有口令一律占位符（`<password>`）。真实 DSN 只经环境变量或
> `secret/pg.env` 注入，**不要**贴进工单、shell 历史或本文档的副本里。

---

## 0. 一句话流程

```bash
# ① 源库先 checkpoint（停 Console，或对库执行 PRAGMA wal_checkpoint(TRUNCATE)）
# ② 升级副本：--upgrade-source（只写 <源库>.upgraded.db，原库只读）
# ③ 体检：--dry-run（不写目标库）
# ④ 正式迁移：--source <副本> --target <PG DSN>
# ⑤ 7 项校验 + 应用 smoke
# ⑥ 切 FA_DATABASE_URL → 重启 Console
# （出问题）--rollback --yes 清空目标库重来
```

---

## 1. 前置检查（顺序不可颠倒）

| # | 检查 | 命令 / 判据 | 不满足的后果 |
|---|---|---|---|
| 1 | **源库 WAL 已 checkpoint** | 停 Console 后确认；不停就 `sqlite3 <库> 'PRAGMA wal_checkpoint(TRUNCATE);'` | 工具对「`-wal` 有未 checkpoint 帧」的源库 **所有模式 fail-closed**（防静默丢行）。判据：`-wal` 为 0 字节或不存在 |
| 2 | 源库完整 | `sqlite3 <库> 'PRAGMA integrity_check;'` → `ok` | preflight 直接拒绝（exit 1） |
| 3 | 源库已备份 | 只读挂载或 `cp` 一份到备份盘 | 工具本身只读，但升级副本/演练会占磁盘；误删无第二份 |
| 4 | 目标 PG 可达 + 版本 | `psql "<DSN>" -c 'SELECT version();'` ≥ 15 | 启动/迁移预检 fail-closed |
| 5 | `vector` 扩展 | `psql "<DSN>" -c 'CREATE EXTENSION IF NOT EXISTS vector;'` | Console 启动预检失败（`REQUIRED_EXTENSIONS=('vector',)`） |
| 6 | 目标库为空或可覆盖 | `psql "<DSN>" -c '\dt'`；非空则先 `--rollback --yes` | `--fresh` 会拒绝非空库（防误覆盖）；不带 `--resume/--fresh` 时非空即拒绝 |
| 7 | 账号权限 | 目标 schema owner（建表/建列/写数据）+ 可读 `pg_namespace`/`pg_attribute` | 建 schema、补元数据列都会失败（fail-closed 且给可操作文案） |
| 8 | **源库 JSON 列形状**（preflight 闸门 `source_json_shape`） | 逐列解析 JSON；空串 JSON 默认拒绝 | 搬迁前直接拒绝（exit 1）；确认语义后加 `--allow-empty-json`（报告里计数）。**不属于** `--verify-only` 的 7 项校验 |

> 源库还在被 Console 写（v1.0 尚未下线）时，**先停 Console 再 checkpoint**：
> 边车在写入期间删不掉，工具也无法区分「已 checkpoint」与「还有未落盘帧」。

---

## 2. 各步骤命令

### 2.1 升级源库副本（`--upgrade-source`）

v1.0 的历史库可能停留在旧 Alembic revision（v1.0 的 0001→0014 链已在退役时**冻结**
进仓：`scripts/sqlite_upgrade/`，逐条 SQL + sha256 清单）。工具用冻结链把**副本**升到
head，原库只读、字节不变：

```bash
python scripts/migrate_sqlite_to_pg.py --source sqlite:////backup/flash_agent_console.db \
    --upgrade-source --report var/migrate/upgrade-source.json
# 产物默认 <源库去扩展名>.upgraded.db（本例 /backup/flash_agent_console.db → /backup/flash_agent_console.upgraded.db）；也可 --upgrade-destination /backup/console-upgraded.db
# 已存在的目标副本会被拒绝（防止覆盖上次演练结果）
```

判据：报告 `upgrade_source.revisions_applied` 列出逐 revision 结果、`destination_head` ==
冻结链 head、`schema_gaps` 为空（head 对不代表 schema 对，工具会比对真实表/列）、
`source_unchanged=true`（原库 sha256 未变）。

### 2.2 体检（`--dry-run`）

```bash
python scripts/migrate_sqlite_to_pg.py \
    --source sqlite:////backup/flash_agent_console.upgraded.db \
    --target "postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require" \
    --dry-run --allow-empty-json --report var/migrate/dry-run.json
```

`--dry-run` **不写目标库**（不建表、不写行），只做 preflight + 计划 + schema gap 判定；
目标库 head 与代码 head 不一致时 dry-run 也会红（不给假绿灯）。
报告里 `dry_run.would_copy` 是逐表行数，必须与你对源库的盘点一致。

### 2.3 正式迁移

```bash
python scripts/migrate_sqlite_to_pg.py \
    --source sqlite:////backup/flash_agent_console.upgraded.db \
    --target "postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require" \
    --allow-empty-json --report var/migrate/migrate.json
# 中断/失败后继续（幂等：已完成表按「行数 + 内容指纹 + 源 head」跳过）
#   同上 + --resume
# 目标库需要重来
#   同上 + --fresh（要求目标库为空）
```

顺序：`alembic upgrade head`（目标库为空时）→ 逐表 copy（单表一事务，数据+元数据一起
提交，绝不留半截表）→ sequences 对齐 → 7 项校验。

### 2.4 二次校验（`--verify-only`）

```bash
python scripts/migrate_sqlite_to_pg.py \
    --source sqlite:////backup/flash_agent_console.upgraded.db \
    --target "postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require" \
    --verify-only --allow-empty-json --report var/migrate/verify.json
```

7 项校验全绿才允许切流（工具 `VERIFY_CHECKS`，下列顺序即输出顺序）：1) `row_counts` 逐表行数
相等、2) `content_fingerprint` 内容指纹（逐字节序，SQLite `COLLATE BINARY` ↔ PG `COLLATE "C"`）、
3) `pk_set_hash` 主键集合哈希一致、4) `secret_ciphertext` Secret 密文/随机数逐行 sha256 相等、
5) `alembic_head` 源/目标/代码三者一致、6) `foreign_keys` 两端外键无孤儿、
7) `business_invariants` 业务不变量 + `fa_metric_samples` 序列不倒退。

> 源库 **JSON 列形状**不在这 7 项里：它由 preflight 闸门 `source_json_shape` 在搬迁前拦
> （见 §1 第 8 行），`--verify-only` 不会替它兜底。

### 2.5 回退（`--rollback`）

```bash
# 清空目标库全部 fa_ 表 + 删迁移元数据表（保留 schema 与 alembic_version）
python scripts/migrate_sqlite_to_pg.py --rollback --yes \
    --target "postgresql+psycopg://<user>:<password>@<host>:5432/<db>?sslmode=require" \
    --report var/migrate/rollback.json
```

护栏（缺一不可）：

1. **不加 `--yes` → exit 2**，一行不动（破坏性操作必须二次确认）；
2. 目标库必须有本工具写的迁移元数据表 `_migrate_run`，且 `alembic_version` == 代码 head
   —— 证明「这库是本工具迁过的」，否则拒绝清空；
3. 确要认真清一个非本工具迁移过的库：`--force-rollback`（隐含 `--yes`），报告里
   `rollback_guards.forced=true` 留痕。

回退**只清数据不动 DDL**；要连 schema 一起重来用
`alembic downgrade base` + `alembic upgrade head`（或重建 schema）。

---

## 3. `--resume` 的指纹口径（为什么能放心续传）

每搬完一张表，工具在 `_migrate_run` 写一行：`table_name / rows / sha256 / source_head /
done_at`。`--resume` 逐表判定，三者全一致才跳过：

| 判据 | 不一致时 |
|---|---|
| 行数（元数据 vs 源库当前） | 重迁该表，记入 `copy.resume_rejected` |
| 内容指纹（与 copy 同口径重算） | 重迁（源库该表在迁移后被改过） |
| `source_head`（源库 alembic head） | 重迁（源库版本变了，指纹口径不再可比） |

- **追加式表**（如 `fa_audit_events`，带 append-only 删除触发器）不允许「整表替换」：
  `--resume` 发现该表指纹变化会 fail-closed 并指向 `--rollback --yes` 路径，绝不静默删审计。
- **旧版元数据表**（早期工具建的表没有 `source_head` 列）：工具会**自举补列**
  （`ALTER TABLE "_migrate_run" ADD COLUMN IF NOT EXISTS source_head text`，可空列、不改数据），
  再继续 `--resume`/`--verify-only`/`--rollback`；补列失败（无 DDL 权限）时给出可操作文案，
  不会把驱动异常 `UndefinedColumn` 直接抛给运维。

---

## 4. 退出码与失败处置

| 退出码 | 含义 | 处置 |
|---|---|---|
| 0 | 本步成功（`[summary] ok=True`） | 下一步 |
| 1 | preflight/迁移/校验失败（含驱动异常，已脱敏；**`--fresh` 遇到非空库**也在此列——属数据/环境问题而非参数问题） | 看 `[migrate] ERROR` 与 `*.json` 的 `error`/`checks` |
| 2 | 用法错误（缺 `--yes`、`--source` 不是落盘 SQLite、`--rollback` 与 `--allow-empty-json/--fresh/--resume` 组合、`--upgrade-destination` 与源同文件或已存在等） | 按提示改参数；**不是**数据问题 |
| 3 | `--fail-after` 故障注入主动中断（演练用） | 演练后 `--resume` 接着跑 |

高频失败对照：

| 现象 | 原因 | 处置 |
|---|---|---|
| `源库 \`-wal\` 仍有未 checkpoint 帧` | Console 还在写，或没做 checkpoint | 停 Console → `PRAGMA wal_checkpoint(TRUNCATE)` → 重跑 |
| `源库与目标库 schema 不一致` | 目标库 head 落后/超前 | `alembic upgrade head`；或 `--rollback --yes` 后 `--fresh` |
| `目标库已有数据且未指定 --resume/--fresh` | 防覆盖护栏 | 续传加 `--resume`，重来加 `--fresh`（先 rollback） |
| 空串 JSON 被拒 | 严格模式（默认） | 确认语义后用 `--allow-empty-json`（报告里计数） |
| `permission denied` / 42501 | 账号不是 schema owner | 换 owner 账号，或让 DBA 授权 |
| `source_head` 相关文案 | 旧版元数据表 | 工具会自举补列；仍失败按文案手工 `ALTER TABLE` |

---

## 5. 切流与回滚窗口

1. 迁移 + 7 项校验全绿后，才把 Console 的 `FA_DATABASE_URL` 切到 PG DSN；
2. 切流后必须过 `/ready`（`database.alembic_head` == 代码 head、`table_count` ≥ 29、
   `in_recovery=false`、`storage_profile=postgresql`）与登录/列表/发布 smoke；
3. **回滚到 SQLite 不再是产品路径**（运行时已退役）。数据层面的回滚只有两条：
   ① 切流前发现问题 → `--rollback --yes` 清空目标库重来；
   ② 切流后发现问题 → 修 PG 侧（`pg_restore` 回一个备份，见 08 章 §1.4），
   SQLite 源库仅作**只读证据**保留到验收结束。
4. 源库（`.db` + `-wal` + `-shm`）在验收通过后归档保留，不要直接删：它是最后一版数据快照。

---

## 6. 演练与验收（发布门禁）

| 项 | 判据 |
|---|---|
| 两次生产同构快照演练 | 两份 `--report`，7 项校验全绿、行数一致、耗时记录（设计 W4-2） |
| 敏感性 | 迁移后故意改源库 1 行 → `--verify-only` 必须红（命中 `content_fingerprint`） |
| 续传幂等 | `--fail-after N` 中断 → `--resume` 全绿，且 `copy.skipped_resumed` 覆盖已提交表 |
| 回退 | `--rollback --yes` 后目标库 fa_ 表 0 行、元数据表消失；再做一次 `--fresh` 全量重迁 |
| 凭据 | 报告/日志中 0 处 DSN 口令明文（工具对错误文案做了 `redact_urls`） |

---

## 代码依据

- `scripts/migrate_sqlite_to_pg.py`（preflight/copy/sequences/verify/resume/rollback/upgrade-source）
- `scripts/sqlite_upgrade/`（冻结的 0001→0014 SQLite 迁移链 + `manifest.json` sha256 清单）
- `scripts/migrate_and_bootstrap.py`（目标库 schema：`alembic upgrade head` + 角色/管理员引导）
- `console/db/dialect/postgres.py`（启动预检、错误码映射）、`console/db/backup.py`（PG 备份/恢复）
