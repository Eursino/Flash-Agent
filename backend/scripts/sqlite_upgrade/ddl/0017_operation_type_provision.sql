-- ==========================================================================
-- revision     : 0017_operation_type_provision
-- down_revision: 0016_node_docker_tls
-- provenance   : SQLite 退役后 alembic 只产出 PG DDL；本 revision 的 SQLite 分支
--                （v1.2 F1 W2-1）是 12 步表重建：SQLite 无法修改既有 CHECK，
--                故新建同构表 → 拷贝全部行 → DROP 旧表 → RENAME → 重建两条索引。
--                与 console/migrations/versions/0017_* 的 _SQLITE_UPGRADE 逐条一致。
-- 编号         : 合入 main 时 N1 的 0016_node_docker_tls 已占 0016，本卡顺延 0017
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 7
-- ==========================================================================
CREATE TABLE fa_operations__v0017 (
  id TEXT PRIMARY KEY,
  runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE RESTRICT,
  node_id TEXT REFERENCES fa_nodes(id) ON DELETE RESTRICT,
  operation_type TEXT NOT NULL CHECK (operation_type IN ('config_apply','config_rollback','restart','start','stop','recreate','upgrade','rollback','provision','deprovision')),
  idempotency_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','accepted','running','succeeded','failed','timed_out','cancelled','unknown','reconcile_required')),
  phase TEXT NOT NULL DEFAULT '',
  requested_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
  request_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(request_json)),
  result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  error_code TEXT,
  error_message TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  UNIQUE(requested_by,idempotency_key)
)
-- @@stmt
INSERT INTO fa_operations__v0017 (id, runtime_id, node_id, operation_type, idempotency_key, status, phase, requested_by, request_json, result_json, error_code, error_message, created_at, started_at, finished_at) SELECT id, runtime_id, node_id, operation_type, idempotency_key, status, phase, requested_by, request_json, result_json, error_code, error_message, created_at, started_at, finished_at FROM fa_operations
-- @@stmt
DROP TABLE fa_operations
-- @@stmt
ALTER TABLE fa_operations__v0017 RENAME TO fa_operations
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_operation_status ON fa_operations (status,created_at)
-- @@stmt
CREATE INDEX IF NOT EXISTS idx_operation_runtime ON fa_operations (runtime_id,created_at)
-- @@stmt
PRAGMA user_version = 17
