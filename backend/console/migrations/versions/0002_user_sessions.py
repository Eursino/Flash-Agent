"""0002 — 服务端会话表 fa_user_sessions（SEC-001 会话过期 / 强制退出）

Revision ID: 0002_user_sessions
Revises: 0001_initial
Create Date: 2026-11-19 (UTC)

基线 DDL 的 25 张表不含会话表，而 SEC-001 要求可撤销的登录会话与「强制退出」。
此迁移只新增一张表，不修改任何基线表；token 仅存 SHA-256 摘要。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_user_sessions"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: PostgreSQL 分支（v1.1 W4-6：SQLite 方言退役，迁移不再生成 SQLite DDL）。
_PG_UPGRADE: tuple[str, ...] = (
    """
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_sessions_user "
    "ON fa_user_sessions(user_id, expires_at)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_user_sessions_user",
    "DROP TABLE IF EXISTS fa_user_sessions",
)


def upgrade() -> None:
    for statement in _PG_UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in _PG_DOWNGRADE:
        op.execute(statement)
