-- ==========================================================================
-- revision     : 0007_confirmations
-- down_revision: 0006_channel_runtime_scope
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 4
-- ==========================================================================

CREATE TABLE IF NOT EXISTS fa_confirmations (
            id TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            intent_sha256 TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','confirmed','consumed','cancelled')),
            token_sha256 TEXT NOT NULL,
            requested_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
            request_id TEXT,
            requested_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            confirmed_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
            confirmed_at TEXT,
            confirm_method TEXT NOT NULL DEFAULT ''
                CHECK (confirm_method IN ('','token','approver')),
            consumed_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
            consumed_at TEXT,
            UNIQUE (id)
        )
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_confirmations_status ON fa_confirmations(status, expires_at)
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_confirmations_target ON fa_confirmations(target_type, target_id)
-- @@stmt
PRAGMA user_version = 7
