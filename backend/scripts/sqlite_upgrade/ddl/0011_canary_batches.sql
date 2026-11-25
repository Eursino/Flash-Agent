-- ==========================================================================
-- revision     : 0011_canary_batches
-- down_revision: 0010_config_apply_retry
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 5
-- ==========================================================================

ALTER TABLE fa_canary_releases ADD COLUMN batch_size INTEGER NOT NULL DEFAULT 1
-- @@stmt
ALTER TABLE fa_canary_releases ADD COLUMN batches_json TEXT NOT NULL DEFAULT '[]'
-- @@stmt
ALTER TABLE fa_canary_releases ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''
-- @@stmt
CREATE UNIQUE INDEX IF NOT EXISTS uq_canary_idempotency ON fa_canary_releases (created_by, idempotency_key) WHERE idempotency_key <> ''
-- @@stmt
PRAGMA user_version = 11
