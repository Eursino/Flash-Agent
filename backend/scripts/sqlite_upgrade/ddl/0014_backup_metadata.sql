-- ==========================================================================
-- revision     : 0014_backup_metadata
-- down_revision: 0013_config_skill_ack
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 4
-- ==========================================================================

ALTER TABLE fa_backups ADD COLUMN db_dialect TEXT
-- @@stmt
ALTER TABLE fa_backups ADD COLUMN backup_format TEXT
-- @@stmt
ALTER TABLE fa_backups ADD COLUMN server_version TEXT
-- @@stmt
PRAGMA user_version = 14
