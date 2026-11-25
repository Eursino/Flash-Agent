-- ==========================================================================
-- revision     : 0010_config_apply_retry
-- down_revision: 0009_runtime_tag_lower_index
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 4
-- ==========================================================================

ALTER TABLE fa_config_assignments ADD COLUMN apply_attempts INTEGER NOT NULL DEFAULT 0
-- @@stmt
ALTER TABLE fa_config_assignments ADD COLUMN apply_attempts_version_id TEXT
-- @@stmt
ALTER TABLE fa_runtimes ADD COLUMN health_components_json TEXT NOT NULL DEFAULT '{}'
-- @@stmt
PRAGMA user_version = 10
