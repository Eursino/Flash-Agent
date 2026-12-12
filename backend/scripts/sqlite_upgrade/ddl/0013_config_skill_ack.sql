-- ==========================================================================
-- revision     : 0013_config_skill_ack
-- down_revision: 0012_skill_model
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 4
-- ==========================================================================

ALTER TABLE fa_config_versions ADD COLUMN privileged_ack_by TEXT
-- @@stmt
ALTER TABLE fa_config_versions ADD COLUMN privileged_ack_at TEXT
-- @@stmt
ALTER TABLE fa_config_versions ADD COLUMN privileged_ack_sha256 TEXT
-- @@stmt
PRAGMA user_version = 13
