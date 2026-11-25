"""0008 — Runtime 标签（CM-006）

Revision ID: 0008_runtime_tags
Revises: 0007_confirmations
Create Date: 2026-11-24 (UTC)

新增 ``fa_runtime_tags``：Runtime 的自由标签（运维业务归属），与「分组」互补。

- ``(runtime_id, tag)`` 唯一：重复打标幂等，不会积累重复行；
- ``ON DELETE CASCADE``：Runtime **物理删除**时标签一并清理；注销（``status='revoked'``）
  只是软状态，标签保留、仍会计数进词表/筛选（要排除请显式 `?status=` 过滤）；
- ``idx_runtime_tags_tag``：标签原样索引（区分大小写的等值/前缀比较）；
  大小写不敏感的筛选 ``lower(tag) IN (...)`` 由 ``0009`` 的表达式索引
  ``idx_runtime_tags_tag_lower(lower(tag), runtime_id)`` 支撑；
- ``length(tag) BETWEEN 1 AND 32``：与 API 侧校验同口径，防止绕过 API 写入脏标签。

只新增表与索引，不改写既有 DDL 与既有行。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008_runtime_tags"
down_revision: str | None = "0007_confirmations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: PostgreSQL 分支（v1.1 W3-3）：表结构/DML 双方言一致，仅 user_version 差异。
_PG_UPGRADE: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS fa_runtime_tags (
      id TEXT PRIMARY KEY,
      runtime_id TEXT NOT NULL REFERENCES fa_runtimes(id) ON DELETE CASCADE,
      tag TEXT NOT NULL CHECK (length(tag) BETWEEN 1 AND 32),
      created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      CONSTRAINT uq_fa_runtime_tags_runtime_tag UNIQUE (runtime_id, tag)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_tags_tag ON fa_runtime_tags(tag, runtime_id)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_runtime_tags_tag",
    "DROP TABLE IF EXISTS fa_runtime_tags",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS fa_runtime_tags (
            id TEXT PRIMARY KEY,
            runtime_id TEXT NOT NULL REFERENCES fa_runtimes(id) ON DELETE CASCADE,
            tag TEXT NOT NULL CHECK (length(tag) BETWEEN 1 AND 32),
            created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            CONSTRAINT uq_fa_runtime_tags_runtime_tag UNIQUE (runtime_id, tag)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_runtime_tags_tag "
        "ON fa_runtime_tags(tag, runtime_id)"
    )
    op.execute("PRAGMA user_version = 8")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS idx_runtime_tags_tag")
    op.execute("DROP TABLE IF EXISTS fa_runtime_tags")
    op.execute("PRAGMA user_version = 7")
