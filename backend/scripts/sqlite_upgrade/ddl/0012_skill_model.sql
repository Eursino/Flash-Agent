-- ==========================================================================
-- revision     : 0012_skill_model
-- down_revision: 0011_canary_batches
-- provenance   : v1.1/w4-6 退役前迁移链 @ ab559ab（SQLite 分支，verbatim）
-- 用途         : scripts/migrate_sqlite_to_pg.py --upgrade-source 升级源库副本
-- statements   : 12
-- ==========================================================================

CREATE TABLE fa_skills ( id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', risk_level TEXT NOT NULL DEFAULT 'read_only' CHECK (risk_level IN ('read_only','business_write','privileged')), status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deprecated','archived')), labels_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(labels_json)), owner_id TEXT REFERENCES fa_users(id) ON DELETE SET NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)
-- @@stmt
CREATE INDEX idx_skills_status ON fa_skills (status, updated_at)
-- @@stmt
CREATE TABLE fa_skill_versions ( id TEXT PRIMARY KEY, skill_id TEXT NOT NULL REFERENCES fa_skills(id) ON DELETE RESTRICT, version INTEGER NOT NULL CHECK (version >= 1), status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','revoked')), entry_rel_path TEXT NOT NULL DEFAULT 'SKILL.md', manifest_sha256 TEXT NOT NULL DEFAULT '', file_count INTEGER NOT NULL DEFAULT 0 CHECK (file_count >= 0 AND file_count <= 64), total_bytes INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0 AND total_bytes <= 2097152), changelog TEXT NOT NULL DEFAULT '', based_on_version INTEGER, created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL, created_at TEXT NOT NULL, published_at TEXT, revoked_at TEXT, UNIQUE (skill_id, version), CHECK ((status = 'published') = (published_at IS NOT NULL)))
-- @@stmt
CREATE INDEX idx_skill_versions_status ON fa_skill_versions (skill_id, status, version)
-- @@stmt
CREATE TABLE fa_skill_files ( id TEXT PRIMARY KEY, skill_version_id TEXT NOT NULL REFERENCES fa_skill_versions(id) ON DELETE RESTRICT, rel_path TEXT NOT NULL, sha256 TEXT NOT NULL, body TEXT NOT NULL, size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0 AND size_bytes <= 262144), content_kind TEXT NOT NULL CHECK (content_kind IN ('doc','script','asset')), UNIQUE (skill_version_id, rel_path))
-- @@stmt
CREATE INDEX idx_skill_files_version ON fa_skill_files (skill_version_id)
-- @@stmt
CREATE TABLE fa_skill_dependencies ( id TEXT PRIMARY KEY, skill_version_id TEXT NOT NULL REFERENCES fa_skill_versions(id) ON DELETE RESTRICT, depends_on_skill_id TEXT NOT NULL REFERENCES fa_skills(id) ON DELETE RESTRICT, version_constraint TEXT NOT NULL, optional INTEGER NOT NULL DEFAULT 0 CHECK (optional IN (0,1)), UNIQUE (skill_version_id, depends_on_skill_id))
-- @@stmt
CREATE TABLE fa_skill_bindings ( id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES fa_profiles(id) ON DELETE CASCADE, skill_id TEXT NOT NULL REFERENCES fa_skills(id) ON DELETE RESTRICT, version_policy TEXT NOT NULL DEFAULT 'pinned' CHECK (version_policy IN ('pinned','follow_published')), pinned_version_id TEXT REFERENCES fa_skill_versions(id) ON DELETE SET NULL, priority INTEGER NOT NULL DEFAULT 100, enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)), created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (profile_id, skill_id), CHECK (version_policy <> 'pinned' OR pinned_version_id IS NOT NULL))
-- @@stmt
CREATE INDEX idx_skill_bindings_profile ON fa_skill_bindings (profile_id, priority)
-- @@stmt
CREATE TABLE fa_config_skill_snapshots ( config_version_id TEXT NOT NULL REFERENCES fa_config_versions(id) ON DELETE CASCADE, skill_id TEXT NOT NULL, skill_version_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL, resolved_at TEXT NOT NULL, PRIMARY KEY (config_version_id, skill_id))
-- @@stmt
CREATE INDEX idx_config_skill_snapshots_skill ON fa_config_skill_snapshots (skill_id, skill_version_id)
-- @@stmt
PRAGMA user_version = 12
