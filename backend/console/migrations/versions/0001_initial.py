"""0001 — Console SQLite DDL 基线（25 张 fa_ 表）

Revision ID: 0001_initial
Revises:
Create Date: 2026-11-19 (UTC)

DDL 与 docs/FlashAgent_Console_SQLite_schema_v1.sql 逐句一致（除 PRAGMA / 事务包裹，
PRAGMA 由 console/db/base.py 的连接事件负责）。tests/test_db_schema.py 会把
「本迁移产出的库」与「基线 SQL 产出的库」的 sqlite_master 做归一化比对。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS fa_users (
      id TEXT PRIMARY KEY,
      username TEXT NOT NULL UNIQUE COLLATE NOCASE,
      display_name TEXT NOT NULL DEFAULT '',
      password_hash TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled','locked')),
      last_login_at TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_roles (
      id TEXT PRIMARY KEY,
      code TEXT NOT NULL UNIQUE,
      name TEXT NOT NULL,
      permissions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(permissions_json)),
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_user_roles (
      user_id TEXT NOT NULL REFERENCES fa_users(id) ON DELETE CASCADE,
      role_id TEXT NOT NULL REFERENCES fa_roles(id) ON DELETE CASCADE,
      scope_type TEXT NOT NULL DEFAULT 'global' CHECK (scope_type IN ('global','runtime_group','runtime')),
      scope_id TEXT NOT NULL DEFAULT '',
      PRIMARY KEY (user_id, role_id, scope_type, scope_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_nodes (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      host_label TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','online','degraded','offline','revoked')),
      version TEXT NOT NULL DEFAULT '',
      protocol_version TEXT NOT NULL DEFAULT '',
      capabilities_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(capabilities_json)),
      last_seen_at TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_config_templates (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      scope_type TEXT NOT NULL CHECK (scope_type IN ('global','runtime_group','runtime')),
      scope_id TEXT NOT NULL DEFAULT '',
      schema_version TEXT NOT NULL DEFAULT '1.0',
      body_json TEXT NOT NULL CHECK (json_valid(body_json)),
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      UNIQUE (name, scope_type, scope_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_config_versions (
      id TEXT PRIMARY KEY,
      template_id TEXT NOT NULL REFERENCES fa_config_templates(id) ON DELETE RESTRICT,
      version_no INTEGER NOT NULL CHECK (version_no >= 1),
      status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','validated','published','retired')),
      schema_version TEXT NOT NULL DEFAULT '1.0',
      body_json TEXT NOT NULL CHECK (json_valid(body_json)),
      body_sha256 TEXT NOT NULL,
      change_summary TEXT NOT NULL DEFAULT '',
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      published_at TEXT,
      UNIQUE(template_id, version_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_runtimes (
      id TEXT PRIMARY KEY,
      node_id TEXT REFERENCES fa_nodes(id) ON DELETE RESTRICT,
      name TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','online','degraded','offline','revoked')),
      runtime_version TEXT NOT NULL DEFAULT '',
      protocol_version TEXT NOT NULL DEFAULT '',
      capabilities_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(capabilities_json)),
      desired_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
      applied_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
      last_good_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
      effective_config_sha256 TEXT,
      last_seen_at TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      UNIQUE(node_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_runtime_groups (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      description TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_runtime_group_members (
      group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE CASCADE,
      runtime_id TEXT NOT NULL REFERENCES fa_runtimes(id) ON DELETE CASCADE,
      PRIMARY KEY(group_id, runtime_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_enrollment_tokens (
      id TEXT PRIMARY KEY,
      device_type TEXT NOT NULL CHECK (device_type IN ('node','runtime')),
      target_id TEXT NOT NULL,
      token_hash TEXT NOT NULL UNIQUE,
      expires_at TEXT NOT NULL,
      consumed_at TEXT,
      revoked_at TEXT,
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_device_credentials (
      id TEXT PRIMARY KEY,
      device_type TEXT NOT NULL CHECK (device_type IN ('node','runtime')),
      device_id TEXT NOT NULL,
      credential_hash TEXT NOT NULL UNIQUE,
      status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','rotating','revoked','expired')),
      issued_at TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      revoked_at TEXT,
      last_used_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_secrets (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      encrypted_value BLOB NOT NULL,
      nonce BLOB NOT NULL,
      key_version INTEGER NOT NULL CHECK (key_version >= 1),
      algorithm TEXT NOT NULL DEFAULT 'AES-256-GCM',
      rotated_at TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_secret_bindings (
      id TEXT PRIMARY KEY,
      secret_id TEXT NOT NULL REFERENCES fa_secrets(id) ON DELETE RESTRICT,
      resource_type TEXT NOT NULL CHECK (resource_type IN ('provider','mcp','channel','runtime','node','memory')),
      resource_id TEXT NOT NULL,
      purpose TEXT NOT NULL,
      created_at TEXT NOT NULL,
      UNIQUE(secret_id, resource_type, resource_id, purpose)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_provider_presets (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      base_url TEXT NOT NULL,
      model_id TEXT NOT NULL,
      provider_kind TEXT NOT NULL DEFAULT 'openai_compatible' CHECK (provider_kind IN ('openai_compatible','custom_adapter')),
      options_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(options_json)),
      secret_ref_id TEXT REFERENCES fa_secrets(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_profiles (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      slug TEXT NOT NULL UNIQUE,
      description TEXT NOT NULL DEFAULT '',
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_profile_artifacts (
      id TEXT PRIMARY KEY,
      profile_id TEXT NOT NULL REFERENCES fa_profiles(id) ON DELETE RESTRICT,
      kind TEXT NOT NULL CHECK (kind IN ('SOUL','AGENTS','SKILL','USER','MEMORY','OTHER')),
      path TEXT NOT NULL DEFAULT '',
      version INTEGER NOT NULL CHECK (version >= 1),
      sha256 TEXT NOT NULL,
      body TEXT NOT NULL,
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      UNIQUE(profile_id, kind, path, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_mcp_servers (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      transport TEXT NOT NULL CHECK (transport IN ('stdio','http','sse')),
      endpoint TEXT,
      settings_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(settings_json)),
      risk_level TEXT NOT NULL DEFAULT 'read_only' CHECK (risk_level IN ('read_only','business_write','privileged')),
      secret_ref_id TEXT REFERENCES fa_secrets(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_channels (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      channel_type TEXT NOT NULL CHECK (channel_type IN ('wecom','web','cli','other')),
      settings_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(settings_json)),
      secret_ref_id TEXT REFERENCES fa_secrets(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_config_assignments (
      id TEXT PRIMARY KEY,
      runtime_id TEXT NOT NULL UNIQUE REFERENCES fa_runtimes(id) ON DELETE RESTRICT,
      desired_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
      applied_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
      last_good_version_id TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
      reconcile_status TEXT NOT NULL DEFAULT 'in_sync' CHECK (reconcile_status IN ('in_sync','pending','applying','drift','failed','unknown')),
      last_error_code TEXT,
      last_reconciled_at TEXT,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_operations (
      id TEXT PRIMARY KEY,
      runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE RESTRICT,
      node_id TEXT REFERENCES fa_nodes(id) ON DELETE RESTRICT,
      operation_type TEXT NOT NULL CHECK (operation_type IN ('config_apply','config_rollback','restart','start','stop','recreate','upgrade','rollback')),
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
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_operation_events (
      id TEXT PRIMARY KEY,
      operation_id TEXT NOT NULL REFERENCES fa_operations(id) ON DELETE RESTRICT,
      sequence INTEGER NOT NULL CHECK (sequence >= 1),
      phase TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL,
      message TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL,
      UNIQUE(operation_id,sequence)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_test_runs (
      id TEXT PRIMARY KEY,
      runtime_id TEXT NOT NULL REFERENCES fa_runtimes(id) ON DELETE RESTRICT,
      level TEXT NOT NULL CHECK (level IN ('health','provider','mcp','agent_e2e','release_smoke')),
      mode TEXT NOT NULL DEFAULT 'fast_tool',
      status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','timed_out','cancelled')),
      idempotency_key TEXT NOT NULL,
      request_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(request_json)),
      metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metrics_json)),
      result_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(result_json)),
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      finished_at TEXT,
      UNIQUE(created_by,idempotency_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_metric_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      runtime_id TEXT NOT NULL REFERENCES fa_runtimes(id) ON DELETE RESTRICT,
      bucket_start TEXT NOT NULL,
      sample_count INTEGER NOT NULL DEFAULT 0 CHECK (sample_count >= 0),
      ttft_p95_ms INTEGER,
      ttfv_p95_ms INTEGER,
      total_p95_ms INTEGER,
      model_calls_avg REAL,
      success_count INTEGER NOT NULL DEFAULT 0,
      error_count INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,
      UNIQUE(runtime_id,bucket_start)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_audit_events (
      id TEXT PRIMARY KEY,
      actor_id TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      actor_type TEXT NOT NULL DEFAULT 'user' CHECK (actor_type IN ('user','runtime','node','system')),
      action TEXT NOT NULL,
      target_type TEXT NOT NULL,
      target_id TEXT NOT NULL,
      request_id TEXT,
      ip_address TEXT,
      before_sha256 TEXT,
      after_sha256 TEXT,
      detail_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
      outcome TEXT NOT NULL CHECK (outcome IN ('allowed','denied','success','failure')),
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fa_backups (
      id TEXT PRIMARY KEY,
      file_path TEXT NOT NULL,
      status TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','restored')),
      size_bytes INTEGER,
      checksum TEXT,
      started_at TEXT NOT NULL,
      completed_at TEXT,
      error_message TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_status ON fa_runtimes(status,last_seen_at)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_node ON fa_runtimes(node_id,status)",
    "CREATE INDEX IF NOT EXISTS idx_node_status ON fa_nodes(status,last_seen_at)",
    "CREATE INDEX IF NOT EXISTS idx_enroll_target ON fa_enrollment_tokens(device_type,target_id,expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_device_status ON fa_device_credentials(device_type,device_id,status,expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_config_status ON fa_config_versions(template_id,status,version_no)",
    "CREATE INDEX IF NOT EXISTS idx_config_reconcile ON fa_config_assignments(reconcile_status,updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_operation_status ON fa_operations(status,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_operation_runtime ON fa_operations(runtime_id,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_operation_events ON fa_operation_events(operation_id,sequence)",
    "CREATE INDEX IF NOT EXISTS idx_test_runtime ON fa_test_runs(runtime_id,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_metric_time ON fa_metric_samples(runtime_id,bucket_start)",
    "CREATE INDEX IF NOT EXISTS idx_audit_time ON fa_audit_events(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_actor ON fa_audit_events(actor_id,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_profile_artifacts ON fa_profile_artifacts(profile_id,kind,version)",
)

_TABLES_IN_DROP_ORDER: tuple[str, ...] = (
    "fa_backups",
    "fa_audit_events",
    "fa_metric_samples",
    "fa_test_runs",
    "fa_operation_events",
    "fa_operations",
    "fa_config_assignments",
    "fa_channels",
    "fa_mcp_servers",
    "fa_profile_artifacts",
    "fa_profiles",
    "fa_provider_presets",
    "fa_secret_bindings",
    "fa_secrets",
    "fa_device_credentials",
    "fa_enrollment_tokens",
    "fa_runtime_group_members",
    "fa_runtime_groups",
    "fa_runtimes",
    "fa_config_versions",
    "fa_config_templates",
    "fa_nodes",
    "fa_user_roles",
    "fa_roles",
    "fa_users",
)

BASELINE_TABLE_COUNT = 25


def upgrade() -> None:
    for statement in _DDL:
        op.execute(statement)
    op.execute("PRAGMA user_version = 1")


def downgrade() -> None:
    for table in _TABLES_IN_DROP_ORDER:
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("PRAGMA user_version = 0")
