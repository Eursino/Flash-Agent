# 权威 PG 草案在 W3-3 的改动记录（`docs/schema_postgres_v1.1.sql`）

> 该文件位于**项目根 docs/（不在任何 git 仓库内）**，因此改动无法随本卡 commit 落库；
> 本文件逐字记录改动前后内容，便于复核与后续卡追溯。

| 指标 | 改动前（G5-prep 定稿） | 改动后（W3-3） |
|---|---:|---:|
| 行数 | 619 | 635 |
| md5 | `29852a23ff1910807863e9abffcd9839` | `64425e442a42911bfb740823df2ea35e` |
| 语句数（`apply_draft.py` 切分） | 91 | 93（+2 `DROP TRIGGER`） |
| 表 / 索引对象 | 37（含可选 `fa_shared_memory`）/ 101 | 同左（结构未变） |

## 改动 1：删除 F3 的 4 个「设计预留」列

理由：`fa_backups.db_dialect/backup_format/server_version` 与 `fa_config_versions.publish_ack_json`
在 0001–0013 迁移链、`console/db/models.py`、设计文档中**均无实现**，保留即制造永久漂移。
裁决：从草案删除；v1.1 W4 备份适配落地时由**新迁移 + ORM 列**一并补齐。

删除前（A2 段尾）：

```sql
-- v1.1 新增列（不是新表）。
-- ⚠ 2026-11-25 首次实跑对账：这 4 列在 0001–0012 迁移链与 console/db/models.py 中
--   均无对应实现（全仓仅有本文件提到），属「设计预留」。W3 生成正式 DDL 时二选一：
--   补一条迁移 + ORM 列，或从草案删除；不要只留在这里造成 PG 与迁移链漂移。
ALTER TABLE fa_backups ADD COLUMN IF NOT EXISTS db_dialect TEXT NOT NULL DEFAULT 'sqlite';
ALTER TABLE fa_backups ADD COLUMN IF NOT EXISTS backup_format TEXT NOT NULL DEFAULT 'sqlite_file';
ALTER TABLE fa_backups ADD COLUMN IF NOT EXISTS server_version TEXT NOT NULL DEFAULT '';
ALTER TABLE fa_config_versions
  ADD COLUMN IF NOT EXISTS publish_ack_json JSONB NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(publish_ack_json) = 'object');
```

删除后（改为说明注释）：

```sql
-- v1.1 新增列（不是新表）。
-- ⚠ 2026-11-25 首次实跑对账（G5-prep F3）：以下 4 列曾在草案中作为「设计预留」存在，
--   但 0001–0013 迁移链、console/db/models.py 与设计文档中均无对应实现。
--   W3-3 裁决（2026-11-25，本卡 t_1032f262）：**从草案删除**，保持 PG 基线 = Alembic head
--   零漂移；PG 备份落地时（v1.1 W4 备份适配）再由新迁移一并补列 + ORM 字段。
--   已删除：fa_backups.db_dialect / fa_backups.backup_format / fa_backups.server_version /
--           fa_config_versions.publish_ack_json
```

## 改动 2：A2 段补 0004 的 PG 审计追加式触发器

理由：SQLite 用 `RAISE(ABORT)` 触发器实现「审计不可删/不可篡改」（SEC-009）；PG 侧原先草案无对应
对象，迁移 PG 分支若照抄 SQLite 触发器则无法执行，**不补就静默丢失该安全不变量**。

新增内容（与 `0004_m3_resources.py` 的 `_PG_UPGRADE` 逐字一致）：

```sql
-- 0004：追加式审计（SEC-009）—— SQLite 用 RAISE(ABORT) 触发器，PG 用 PL/pgSQL 函数 + 触发器。
-- 允许 actor_id 置空（FK ON DELETE SET NULL 不触发列级 UPDATE 触发器），与 SQLite 语义一致。
CREATE OR REPLACE FUNCTION fa_audit_events_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit events are append-only' USING ERRCODE = 'P0001';
END;
$$;
DROP TRIGGER IF EXISTS trg_audit_no_delete ON fa_audit_events;
CREATE TRIGGER trg_audit_no_delete
  BEFORE DELETE ON fa_audit_events
  FOR EACH ROW EXECUTE FUNCTION fa_audit_events_append_only();
DROP TRIGGER IF EXISTS trg_audit_no_update ON fa_audit_events;
CREATE TRIGGER trg_audit_no_update
  BEFORE UPDATE OF action, target_type, target_id, request_id, ip_address,
                   before_sha256, after_sha256, detail_json, outcome, created_at
  ON fa_audit_events
  FOR EACH ROW EXECUTE FUNCTION fa_audit_events_append_only();
```

`DROP TRIGGER IF EXISTS` 前置使草案可**幂等重跑**：`apply_draft.py --keep` 二次执行 93/93 语句 0 错。

## 改动 3：头部覆盖范围说明

```diff
---   A2. 迁移链 0002–0011 追加的 5 张表 / 12 列 / 13 索引（补齐，缺了就不是 head 结构）
+--   A2. 迁移链 0002–0011 追加的 5 张表 / 12 列 / 13 索引 + 审计追加式触发器（补齐，缺了就不是 head 结构）
```

## 复跑证据

- `draft_apply.json`：重建库后 93/93 语句 0 失败；
- `draft_apply_rerun.json`：同库幂等重跑 93/93 语句 0 失败；
- `structural_diff.json`：与迁移产物 `drift_free=true`（表 36=36 / 列 337=337 / 索引 98=98 / 约束 188=188）。
