-- ==========================================================================
-- revision     : 0004_m3_resources
-- down_revision: 0003_control_plane
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 7
-- ==========================================================================

CREATE TABLE IF NOT EXISTS fa_canary_releases (
          id TEXT PRIMARY KEY,
          group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE RESTRICT,
          config_version_id TEXT NOT NULL REFERENCES fa_config_versions(id) ON DELETE RESTRICT,
          status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','pilot_applied','expanding','succeeded','stopped','failed')),
          phase TEXT NOT NULL DEFAULT 'pilot',
          pilot_runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL,
          members_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(members_json)),
          results_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(results_json)),
          stop_reason TEXT,
          created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_canary_group ON fa_canary_releases(group_id, created_at)
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_canary_status ON fa_canary_releases(status, updated_at)
-- @@stmt
CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
        BEFORE DELETE ON fa_audit_events
        BEGIN
          SELECT RAISE(ABORT, 'audit events are append-only');
        END
-- @@stmt
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
        BEFORE UPDATE OF action, target_type, target_id, request_id, ip_address,
                         before_sha256, after_sha256, detail_json, outcome, created_at
        ON fa_audit_events
        BEGIN
          SELECT RAISE(ABORT, 'audit events are append-only');
        END
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_metric_retention ON fa_metric_samples(bucket_start)
-- @@stmt
PRAGMA user_version = 4
