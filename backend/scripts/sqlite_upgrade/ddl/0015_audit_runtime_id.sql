-- ==========================================================================
-- revision     : 0015_audit_runtime_id
-- down_revision: 0014_backup_metadata
-- provenance   : SQLite 退役后 alembic 只产出 PG DDL；本 revision 只用方言无关
--                API（op.add_column / op.create_index），按 SQLite 等价语句追加
--                （v1.2 F2 W1-4，与 console/migrations/versions/0015_* 逐条对应）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 3
-- ==========================================================================

ALTER TABLE fa_audit_events ADD COLUMN runtime_id TEXT
-- @@stmt
CREATE INDEX idx_audit_runtime ON fa_audit_events (runtime_id, created_at)
-- @@stmt
PRAGMA user_version = 15
