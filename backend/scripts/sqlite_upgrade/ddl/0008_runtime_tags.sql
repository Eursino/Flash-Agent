-- ==========================================================================
-- revision     : 0008_runtime_tags
-- down_revision: 0007_confirmations
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 3
-- ==========================================================================

CREATE TABLE IF NOT EXISTS fa_runtime_tags (
            id TEXT PRIMARY KEY,
            runtime_id TEXT NOT NULL REFERENCES fa_runtimes(id) ON DELETE CASCADE,
            tag TEXT NOT NULL CHECK (length(tag) BETWEEN 1 AND 32),
            created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            CONSTRAINT uq_fa_runtime_tags_runtime_tag UNIQUE (runtime_id, tag)
        )
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_runtime_tags_tag ON fa_runtime_tags(tag, runtime_id)
-- @@stmt
PRAGMA user_version = 8
