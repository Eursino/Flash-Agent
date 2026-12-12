-- ==========================================================================
-- revision     : 0009_runtime_tag_lower_index
-- down_revision: 0008_runtime_tags
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 2
-- ==========================================================================

CREATE INDEX IF NOT EXISTS idx_runtime_tags_tag_lower ON fa_runtime_tags(lower(tag), runtime_id)
-- @@stmt
PRAGMA user_version = 9
