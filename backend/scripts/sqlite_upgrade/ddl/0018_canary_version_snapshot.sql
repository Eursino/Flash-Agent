-- ==========================================================================
-- revision     : 0018_canary_version_snapshot
-- down_revision: 0017_operation_type_provision
-- provenance   : v1.3 方案甲（t_b89ab7c1）—— 迁移模块 _SQLITE_UPGRADE + user_version
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 8
-- ==========================================================================

CREATE TABLE fa_canary_releases__v0018 (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE RESTRICT,
  config_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
  config_version_no INTEGER,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','pilot_applied','expanding','succeeded','stopped','failed')),
  phase TEXT NOT NULL DEFAULT 'pilot',
  pilot_runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL,
  members_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(members_json)),
  results_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(results_json)),
  batch_size INTEGER NOT NULL DEFAULT 1,
  batches_json TEXT NOT NULL DEFAULT '[]',
  idempotency_key TEXT NOT NULL DEFAULT '',
  stop_reason TEXT,
  created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
-- @@stmt
INSERT INTO fa_canary_releases__v0018 (id, group_id, config_version_id, config_version_no, status, phase, pilot_runtime_id, members_json, results_json, batch_size, batches_json, idempotency_key, stop_reason, created_by, created_at, updated_at) SELECT c.id, c.group_id, c.config_version_id, v.version_no, c.status, c.phase, c.pilot_runtime_id, c.members_json, c.results_json, c.batch_size, c.batches_json, c.idempotency_key, c.stop_reason, c.created_by, c.created_at, c.updated_at FROM fa_canary_releases AS c LEFT JOIN fa_config_versions AS v ON c.config_version_id = v.id
-- @@stmt
DROP TABLE fa_canary_releases
-- @@stmt
ALTER TABLE fa_canary_releases__v0018 RENAME TO fa_canary_releases
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_canary_group ON fa_canary_releases (group_id,created_at)
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_canary_status ON fa_canary_releases (status,updated_at)
-- @@stmt
CREATE UNIQUE INDEX IF NOT EXISTS uq_canary_idempotency ON fa_canary_releases (created_by, idempotency_key) WHERE idempotency_key <> ''
-- @@stmt
PRAGMA user_version = 18
