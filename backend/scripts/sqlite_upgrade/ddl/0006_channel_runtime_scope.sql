-- ==========================================================================
-- revision     : 0006_channel_runtime_scope
-- down_revision: 0005_artifact_status
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 4
-- ==========================================================================

ALTER TABLE fa_channels ADD COLUMN runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL
-- @@stmt
CREATE INDEX IF NOT EXISTS ix_fa_channels_runtime_id ON fa_channels(runtime_id)
-- @@stmt
UPDATE fa_channels SET runtime_id = (SELECT id FROM fa_runtimes ORDER BY created_at, id LIMIT 1) WHERE runtime_id IS NULL AND (SELECT COUNT(*) FROM fa_runtimes) = 1
-- @@stmt
PRAGMA user_version = 6
