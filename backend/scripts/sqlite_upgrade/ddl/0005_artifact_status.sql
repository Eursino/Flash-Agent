-- ==========================================================================
-- revision     : 0005_artifact_status
-- down_revision: 0004_m3_resources
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 5
-- ==========================================================================

ALTER TABLE fa_profile_artifacts ADD COLUMN status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published'))
-- @@stmt
ALTER TABLE fa_profile_artifacts ADD COLUMN published_at TEXT
-- @@stmt
UPDATE fa_profile_artifacts SET status = 'published', published_at = created_at WHERE published_at IS NULL
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_profile_artifact_status ON fa_profile_artifacts(profile_id, status)
-- @@stmt
PRAGMA user_version = 5
