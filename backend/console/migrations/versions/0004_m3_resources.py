"""0004 — M3 资源与 P1：灰度发布记录表 + 审计追加式保护 + 指标保留索引

Revision ID: 0004_m3_resources
Revises: 0003_control_plane
Create Date: 2026-11-19 (UTC)

1. ``fa_canary_releases``：CFG-008 批量灰度发布（1 台试点 → 分组扩大，失败停止）
   需要跨请求持久化的发布过程状态；基线 25 表没有该实体，以独立迁移引入。
2. ``fa_audit_events`` 追加式保护（SEC-009）：SQLite 触发器禁止 DELETE 与关键列 UPDATE，
   使「不可经普通界面删除」在存储层也成立（普通 UI 本来就没有删除路由）。
   允许 ``actor_id`` 置空（用户删除时 FK ON DELETE SET NULL），不破坏历史语义。
3. 指标保留清理（B-07）：``fa_metric_samples(bucket_start)`` 索引。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_m3_resources"
down_revision: str | None = "0003_control_plane"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

_CANARY_STATUS = (
    "status IN ('pending','pilot_applied','expanding','succeeded','stopped','failed')"
)

#: PostgreSQL 分支（v1.1 W3-3）。
#: - 灰度表 JSON 列 JSONB + jsonb_typeof（数组列 members/batches、对象列 results）；
#: - 追加式审计用 PL/pgSQL 触发器保持 SEC-009 语义（SQLite 的 RAISE(ABORT) 在 PG 不存在）；
#: - 不写 user_version（alembic_version 是唯一事实源）。
_PG_UPGRADE: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS fa_canary_releases (
      id TEXT PRIMARY KEY,
      group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE RESTRICT,
      config_version_id TEXT NOT NULL REFERENCES fa_config_versions(id) ON DELETE RESTRICT,
      status TEXT NOT NULL DEFAULT 'pending' CHECK ({_CANARY_STATUS}),
      phase TEXT NOT NULL DEFAULT 'pilot',
      pilot_runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL,
      members_json JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(members_json) = 'array'),
      results_json JSONB NOT NULL DEFAULT '{{}}'::jsonb
        CHECK (jsonb_typeof(results_json) = 'object'),
      stop_reason TEXT,
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_canary_group ON fa_canary_releases(group_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_canary_status ON fa_canary_releases(status, updated_at)",
    # 追加式审计（SEC-009）：存储层拒绝删除与篡改关键字段，与 SQLite 触发器同语义。
    """
    CREATE OR REPLACE FUNCTION fa_audit_events_append_only() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'audit events are append-only' USING ERRCODE = 'P0001';
    END;
    $$
    """,
    "DROP TRIGGER IF EXISTS trg_audit_no_delete ON fa_audit_events",
    """
    CREATE TRIGGER trg_audit_no_delete
    BEFORE DELETE ON fa_audit_events
    FOR EACH ROW EXECUTE FUNCTION fa_audit_events_append_only()
    """,
    "DROP TRIGGER IF EXISTS trg_audit_no_update ON fa_audit_events",
    """
    CREATE TRIGGER trg_audit_no_update
    BEFORE UPDATE OF action, target_type, target_id, request_id, ip_address,
                     before_sha256, after_sha256, detail_json, outcome, created_at
    ON fa_audit_events
    FOR EACH ROW EXECUTE FUNCTION fa_audit_events_append_only()
    """,
    "CREATE INDEX IF NOT EXISTS idx_metric_retention ON fa_metric_samples(bucket_start)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_metric_retention",
    "DROP TRIGGER IF EXISTS trg_audit_no_update ON fa_audit_events",
    "DROP TRIGGER IF EXISTS trg_audit_no_delete ON fa_audit_events",
    "DROP FUNCTION IF EXISTS fa_audit_events_append_only()",
    "DROP INDEX IF EXISTS idx_canary_status",
    "DROP INDEX IF EXISTS idx_canary_group",
    "DROP TABLE IF EXISTS fa_canary_releases",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS fa_canary_releases (
          id TEXT PRIMARY KEY,
          group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE RESTRICT,
          config_version_id TEXT NOT NULL REFERENCES fa_config_versions(id) ON DELETE RESTRICT,
          status TEXT NOT NULL DEFAULT 'pending' CHECK ({_CANARY_STATUS}),
          phase TEXT NOT NULL DEFAULT 'pilot',
          pilot_runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL,
          members_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(members_json)),
          results_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(results_json)),
          stop_reason TEXT,
          created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_canary_group ON fa_canary_releases(group_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_canary_status ON fa_canary_releases(status, updated_at)"
    )

    # 追加式审计：存储层拒绝删除与篡改关键字段
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
        BEFORE DELETE ON fa_audit_events
        BEGIN
          SELECT RAISE(ABORT, 'audit events are append-only');
        END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
        BEFORE UPDATE OF action, target_type, target_id, request_id, ip_address,
                         before_sha256, after_sha256, detail_json, outcome, created_at
        ON fa_audit_events
        BEGIN
          SELECT RAISE(ABORT, 'audit events are append-only');
        END
        """
    )

    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_metric_retention ON fa_metric_samples(bucket_start)"
    )
    op.execute("PRAGMA user_version = 4")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS idx_metric_retention")
    op.execute("DROP TRIGGER IF EXISTS trg_audit_no_update")
    op.execute("DROP TRIGGER IF EXISTS trg_audit_no_delete")
    op.execute("DROP INDEX IF EXISTS idx_canary_status")
    op.execute("DROP INDEX IF EXISTS idx_canary_group")
    op.execute("DROP TABLE IF EXISTS fa_canary_releases")
    op.execute("PRAGMA user_version = 3")
