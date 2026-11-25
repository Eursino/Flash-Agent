-- ==========================================================================
-- revision     : 0002_user_sessions
-- down_revision: 0001_initial
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 3
-- ==========================================================================

CREATE TABLE IF NOT EXISTS fa_user_sessions (
          id TEXT PRIMARY KEY,
          user_id TEXT NOT NULL REFERENCES fa_users(id) ON DELETE CASCADE,
          token_hash TEXT NOT NULL UNIQUE,
          csrf_hash TEXT NOT NULL,
          user_agent TEXT NOT NULL DEFAULT '',
          ip_address TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL,
          expires_at TEXT NOT NULL,
          revoked_at TEXT,
          last_seen_at TEXT
        )
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON fa_user_sessions(user_id, expires_at)
-- @@stmt
PRAGMA user_version = 2
