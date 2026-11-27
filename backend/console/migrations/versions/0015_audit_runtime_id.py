"""0015 — 审计表增加 runtime 归属列（v1.2 F2 W1-4）

Revision ID: 0015_audit_runtime_id
Revises: 0014_backup_metadata
Create Date: 2026-11-27 (UTC)

设计来源：`docs/design/v1.2/02_http_tool.md` §9.2（D6：TOOL_AUDIT 落
`fa_audit_events`、`actor_type="runtime"`、`actor_id=runtime_id`）。

为什么需要新列：`fa_audit_events.actor_id` 是到 `fa_users.id` 的外键（用户审计的
既有契约），Runtime 不是用户 —— 直接把 runtime_id 写进 `actor_id` 在 PG 上会触发
`ForeignKeyViolation`（本卡实测）。既有 runtime 来源的审计（`runtime.control.hello`
等）把设备身份放在 `target_id`，但工具审计的 `target_id` 已被工具名占用。

因此新增**可空、无外键**的 `runtime_id` 列（历史行留空），并建
`(runtime_id, created_at)` 索引支撑「按 runtime + 时间」查询。可空列无需回填，
方言无关 API（`op.add_column` / `op.create_index`），SQLite 退役后只产出 PG DDL。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_audit_runtime_id"
down_revision: str | None = "0014_backup_metadata"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE = "fa_audit_events"
_COLUMN = "runtime_id"
_INDEX = "idx_audit_runtime"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Text(), nullable=True))
    op.create_index(_INDEX, _TABLE, [_COLUMN, "created_at"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, _COLUMN)
