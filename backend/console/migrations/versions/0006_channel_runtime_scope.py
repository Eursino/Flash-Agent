"""0006 — Channel 的 Runtime 归属（复审 MAJOR-02）

Revision ID: 0006_channel_runtime_scope
Revises: 0005_artifact_status
Create Date: 2026-11-21 (UTC)

``fa_channels`` 增加 ``runtime_id``：生效配置按 Runtime 归属下发通道，避免多 Runtime
用同一个 bot_id 重复建连（企微侧互踢 → 无限重连风暴）。

- 列可空：迁移执行时可能还没有 Runtime；``NULL`` 表示历史未归属，由
  ``config_service.channels_section`` 兜底给「最早创建的 Runtime」承接（单 Runtime
  部署升级后行为不变），readiness 会给出 ``CHANNEL_RUNTIME_UNASSIGNED`` 警告提示补归属；
- 只有一个 Runtime 时直接回填，等价于显式归属；
- 只做 ADD COLUMN + 索引，不改写 0001 建立的 DDL 与既有行。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_channel_runtime_scope"
down_revision: str | None = "0005_artifact_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: PostgreSQL 分支（v1.1 W3-3）：ADD COLUMN + 外键 + 索引 + 单 Runtime 回填，均可移植。
_PG_UPGRADE: tuple[str, ...] = (
    "ALTER TABLE fa_channels ADD COLUMN runtime_id TEXT "
    "REFERENCES fa_runtimes(id) ON DELETE SET NULL",
    "CREATE INDEX IF NOT EXISTS ix_fa_channels_runtime_id ON fa_channels(runtime_id)",
    "UPDATE fa_channels SET runtime_id = "
    "(SELECT id FROM fa_runtimes ORDER BY created_at, id LIMIT 1) "
    "WHERE runtime_id IS NULL AND (SELECT COUNT(*) FROM fa_runtimes) = 1",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS ix_fa_channels_runtime_id",
    "ALTER TABLE fa_channels DROP COLUMN runtime_id",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        "ALTER TABLE fa_channels ADD COLUMN runtime_id TEXT "
        "REFERENCES fa_runtimes(id) ON DELETE SET NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_fa_channels_runtime_id ON fa_channels(runtime_id)"
    )
    # 单 Runtime 部署：历史通道直接归属到唯一 Runtime（回填后与显式归属等价）。
    op.execute(
        "UPDATE fa_channels SET runtime_id = "
        "(SELECT id FROM fa_runtimes ORDER BY created_at, id LIMIT 1) "
        "WHERE runtime_id IS NULL AND (SELECT COUNT(*) FROM fa_runtimes) = 1"
    )
    op.execute("PRAGMA user_version = 6")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS ix_fa_channels_runtime_id")
    op.execute("ALTER TABLE fa_channels DROP COLUMN runtime_id")
    op.execute("PRAGMA user_version = 5")
