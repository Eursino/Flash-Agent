"""0007 — 高风险操作二次确认凭据（SEC-007）

Revision ID: 0007_confirmations
Revises: 0006_channel_runtime_scope
Create Date: 2026-11-24 (UTC)

新增 ``fa_confirmations``：把「发起确认 → 确认 → 执行」落成可审计的一行。

- ``intent_sha256`` 绑定具体变更内容，避免「确认 A 执行 B」的偷换；
- ``token_sha256`` 只存一次性凭据摘要，明文不落库；
- 状态机 ``pending → confirmed → consumed``（``cancelled`` 为人工撤销）。

只新增表与索引，不改写既有 DDL 与既有行。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0007_confirmations"
down_revision: str | None = "0006_channel_runtime_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: PostgreSQL 分支（v1.1 W3-3）。SQLite head 上 `UNIQUE (id)` 与主键重复（G5-prep F5），
#: PG 侧不再重复建索引（与 docs/schema_postgres_v1.1.sql A2 段一致）。
_PG_UPGRADE: tuple[str, ...] = (
    """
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
      consumed_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_confirmations_status "
    "ON fa_confirmations(status, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_confirmations_target "
    "ON fa_confirmations(target_type, target_id)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_confirmations_target",
    "DROP INDEX IF EXISTS idx_confirmations_status",
    "DROP TABLE IF EXISTS fa_confirmations",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        """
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
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_confirmations_status "
        "ON fa_confirmations(status, expires_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_confirmations_target "
        "ON fa_confirmations(target_type, target_id)"
    )
    op.execute("PRAGMA user_version = 7")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS idx_confirmations_target")
    op.execute("DROP INDEX IF EXISTS idx_confirmations_status")
    op.execute("DROP TABLE IF EXISTS fa_confirmations")
    op.execute("PRAGMA user_version = 6")
