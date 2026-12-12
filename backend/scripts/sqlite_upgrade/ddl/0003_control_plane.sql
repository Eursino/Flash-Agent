-- ==========================================================================
-- revision     : 0003_control_plane
-- down_revision: 0002_user_sessions
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 9
-- ==========================================================================

ALTER TABLE fa_config_versions ADD COLUMN apply_status TEXT NOT NULL DEFAULT '' CHECK (apply_status IN ('', 'applying', 'applied', 'failed', 'rolled_back'))
-- @@stmt
ALTER TABLE fa_config_versions ADD COLUMN applied_at TEXT
-- @@stmt
ALTER TABLE fa_config_versions ADD COLUMN rolled_back_at TEXT
-- @@stmt
ALTER TABLE fa_config_versions ADD COLUMN applied_config_json TEXT
-- @@stmt
ALTER TABLE fa_runtimes ADD COLUMN applied_config_json TEXT
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_config_apply_status ON fa_config_versions(apply_status, status)
-- @@stmt
CREATE TABLE IF NOT EXISTS fa_control_messages (
          id TEXT PRIMARY KEY,
          device_type TEXT NOT NULL CHECK (device_type IN ('node','runtime')),
          device_id TEXT NOT NULL,
          direction TEXT NOT NULL CHECK (direction IN ('inbound','outbound')),
          message_id TEXT NOT NULL,
          message_type TEXT NOT NULL,
          correlation_id TEXT,
          received_at TEXT NOT NULL,
          response_json TEXT,
          UNIQUE (device_type, device_id, direction, message_id)
        )
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_control_messages_time ON fa_control_messages(received_at)
-- @@stmt
PRAGMA user_version = 3
