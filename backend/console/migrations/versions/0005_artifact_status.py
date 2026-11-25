"""0005 — Artifact 草稿/发布状态（M-09 / UI-08）

Revision ID: 0005_artifact_status
Revises: 0004_m3_resources
Create Date: 2026-11-19 (UTC)

``fa_profile_artifacts`` 增加 ``status``（draft/published）与 ``published_at``。

- 新建版本一律 ``draft``，不再"最新版本即生效"；只有经过 ``:publish`` 的版本才生效，
  这样 UI-08「草稿不影响线上」在数据层成立；
- 生效版本 = 同 ``(profile_id, kind, path)`` 下 ``published_at`` 最新的一条，无需新增
  指针表（也就不会引入新的跨表约束）；
- 基线表结构保持不变：只做 ADD COLUMN，不改写 0001 建立的 DDL 与既有行。
  既有行（0001~0004 期间写入）按旧语义"最新版本即生效"回填为 ``published``，
  避免升级后存量 Profile 的有效文件突然不可见；新行一律从 ``draft`` 开始。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_artifact_status"
down_revision: str | None = "0004_m3_resources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_STATUS_CHECK = "status IN ('draft','published')"

#: PostgreSQL 分支（v1.1 W3-3）。ADD COLUMN 语法双方言一致，回填 UPDATE 同样可移植；

#: 差异只在 user_version（PG 不写）。
_PG_UPGRADE: tuple[str, ...] = (
    "ALTER TABLE fa_profile_artifacts ADD COLUMN status TEXT NOT NULL "
    f"DEFAULT 'draft' CHECK ({_STATUS_CHECK})",
    "ALTER TABLE fa_profile_artifacts ADD COLUMN published_at TEXT",
    "UPDATE fa_profile_artifacts SET status = 'published', "
    "published_at = created_at WHERE published_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_profile_artifact_status "
    "ON fa_profile_artifacts(profile_id, status)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_profile_artifact_status",
    "ALTER TABLE fa_profile_artifacts DROP COLUMN published_at",
    "ALTER TABLE fa_profile_artifacts DROP COLUMN status",
)


def upgrade() -> None:
    for statement in _PG_UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in _PG_DOWNGRADE:
        op.execute(statement)
