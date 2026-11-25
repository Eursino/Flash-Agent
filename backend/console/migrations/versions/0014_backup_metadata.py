"""0014 — 备份元数据列（v1.1 W3-4）

Revision ID: 0014_backup_metadata
Revises: 0013_config_skill_ack
Create Date: 2026-11-25 (UTC)

设计来源：`docs/design/v1.1/01_postgresql_migration.md` §5.6「备份、容量与运维」。

PG 备份产物是 `pg_dump --format=custom` 归档，与 SQLite 的「整库文件副本」在
格式、恢复方式、服务端版本上都不同。`fa_backups` 单表容纳两种产物，必须记下
「这条记录是什么格式、由哪个方言、哪个服务端版本产生的」，否则恢复/审计时只能
靠猜（文件扩展名不可信，历史 `file_path` 甚至允许网络盘挂载点）。

新增三列（全部可空，历史记录留空）：

``db_dialect``      产生备份的方言 profile 名（`sqlite` / `postgresql`）
``backup_format``   产物格式（SQLite 库文件 `sqlite`；PG `custom` 归档）
``server_version``  源库服务端版本（PG `16.16`；SQLite 留空）

双方言规则（`01_postgresql_migration.md` §5.3）：只使用 `op.add_column` +
`sa.Text` 这类方言无关 API，不加 `PRAGMA` / `json_valid` / 原生 SQL。可空列无需
回填，PostgreSQL 上可直接在存量表上执行；降级逐列 drop。

方言口径（v1.1 W4-6）：SQLite 已退役，本迁移不再写 `user_version`；版本事实源是
`alembic_version`。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_backup_metadata"
down_revision: str | None = "0013_config_skill_ack"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE = "fa_backups"

#: 本迁移新增的列（顺序即添加/删除顺序；全部可空，无默认值）
_COLUMNS: tuple[str, ...] = (
    "db_dialect",
    "backup_format",
    "server_version",
)


def upgrade() -> None:
    for column in _COLUMNS:
        op.add_column(_TABLE, sa.Column(column, sa.Text(), nullable=True))


def downgrade() -> None:
    for column in reversed(_COLUMNS):
        op.drop_column(_TABLE, column)
