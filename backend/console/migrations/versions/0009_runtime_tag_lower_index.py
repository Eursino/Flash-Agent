"""0009 — Runtime 标签大小写不敏感筛选的表达式索引（CM-003 R1 m6）

Revision ID: 0009_runtime_tag_lower_index
Revises: 0008_runtime_tags
Create Date: 2026-11-24 (UTC)

背景（CM-003 R1 审查 MINOR m6）：标签是**大小写不敏感**语义，库内保留原写法，
因此 ``GET /runtimes?tag=...`` 的比较是 ``lower(tag) IN (...)``（还要
``count(distinct lower(tag))`` 做 AND 语义）。``0008`` 的 ``idx_runtime_tags_tag(tag,
runtime_id)`` 对**表达式** ``lower(tag)`` 不生效，实测执行计划退化为
``SCAN fa_runtime_tags`` + ``USE TEMP B-TREE FOR count(DISTINCT)`` —— 「按标签筛选走索引」
的结论不成立（标签表约 20×Runtime 数，规模上升后每次筛选都全表扫）。

本迁移新增表达式索引 ``idx_runtime_tags_tag_lower(lower(tag), runtime_id)``：
筛选直接命中该索引（``SEARCH ... USING COVERING INDEX``），计数不再需要临时 B 树。

只新增索引，不改既有 DDL 与既有行；``idx_runtime_tags_tag`` 保留（区分大小写的前缀/
等值比较仍可用）。降级时只删本索引。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0009_runtime_tag_lower_index"
down_revision: str | None = "0008_runtime_tags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: PostgreSQL 分支（v1.1 W3-3）：表达式索引语法双方言一致（§5.5）。
_PG_UPGRADE: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_runtime_tags_tag_lower "
    "ON fa_runtime_tags(lower(tag), runtime_id)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_runtime_tags_tag_lower",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_runtime_tags_tag_lower "
        "ON fa_runtime_tags(lower(tag), runtime_id)"
    )
    op.execute("PRAGMA user_version = 9")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS idx_runtime_tags_tag_lower")
    op.execute("PRAGMA user_version = 8")
