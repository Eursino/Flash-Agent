"""0003 — M2 控制面：配置版本应用状态 + 控制消息去重表

Revision ID: 0003_control_plane
Revises: 0002_user_sessions
Create Date: 2026-11-19 (UTC)

1. ``fa_config_versions`` 增加 ``apply_status`` / ``applied_at`` / ``rolled_back_at``。
   基线 ``status`` 的 CHECK 只允许 draft/validated/published/retired（不可原地改写已
   发布的基线路由），因此发布后的生命周期 applying/applied/failed/rolled_back 记录在
   ``apply_status``，由 API 统一暴露为 ``lifecycle_status``（见 config_service）。
   这样无需重建被 3 张表外键引用的基线表，也不会改写已发布的内容。
2. 新增 ``fa_control_messages``：入站控制消息的持久化去重与既有结果缓存，
   保证「重复命令返回既有结果」在 Console 重启后仍然成立（§7.5）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_control_plane"
down_revision: str | None = "0002_user_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

_APPLY_STATUS_CHECK = "apply_status IN ('', 'applying', 'applied', 'failed', 'rolled_back')"

#: PostgreSQL 分支（v1.1 W3-3）：JSON 列 JSONB + jsonb_typeof，不写 user_version。
_PG_UPGRADE: tuple[str, ...] = (
    "ALTER TABLE fa_config_versions ADD COLUMN apply_status TEXT NOT NULL DEFAULT '' "
    f"CHECK ({_APPLY_STATUS_CHECK})",
    "ALTER TABLE fa_config_versions ADD COLUMN applied_at TEXT",
    "ALTER TABLE fa_config_versions ADD COLUMN rolled_back_at TEXT",
    "ALTER TABLE fa_config_versions ADD COLUMN applied_config_json JSONB "
    "CHECK (applied_config_json IS NULL OR jsonb_typeof(applied_config_json) = 'object')",
    "ALTER TABLE fa_runtimes ADD COLUMN applied_config_json JSONB "
    "CHECK (applied_config_json IS NULL OR jsonb_typeof(applied_config_json) = 'object')",
    "CREATE INDEX IF NOT EXISTS idx_config_apply_status "
    "ON fa_config_versions(apply_status, status)",
    """
    CREATE TABLE IF NOT EXISTS fa_control_messages (
      id TEXT PRIMARY KEY,
      device_type TEXT NOT NULL CHECK (device_type IN ('node','runtime')),
      device_id TEXT NOT NULL,
      direction TEXT NOT NULL CHECK (direction IN ('inbound','outbound')),
      message_id TEXT NOT NULL,
      message_type TEXT NOT NULL,
      correlation_id TEXT,
      received_at TEXT NOT NULL,
      response_json JSONB CHECK (response_json IS NULL OR jsonb_typeof(response_json) = 'object'),
      UNIQUE (device_type, device_id, direction, message_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_control_messages_time ON fa_control_messages(received_at)",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_control_messages_time",
    "DROP TABLE IF EXISTS fa_control_messages",
    "DROP INDEX IF EXISTS idx_config_apply_status",
    "ALTER TABLE fa_runtimes DROP COLUMN applied_config_json",
    "ALTER TABLE fa_config_versions DROP COLUMN applied_config_json",
    "ALTER TABLE fa_config_versions DROP COLUMN rolled_back_at",
    "ALTER TABLE fa_config_versions DROP COLUMN applied_at",
    "ALTER TABLE fa_config_versions DROP COLUMN apply_status",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        "ALTER TABLE fa_config_versions ADD COLUMN apply_status TEXT NOT NULL DEFAULT '' "
        f"CHECK ({_APPLY_STATUS_CHECK})"
    )
    op.execute("ALTER TABLE fa_config_versions ADD COLUMN applied_at TEXT")
    op.execute("ALTER TABLE fa_config_versions ADD COLUMN rolled_back_at TEXT")
    op.execute("ALTER TABLE fa_config_versions ADD COLUMN applied_config_json TEXT")
    op.execute("ALTER TABLE fa_runtimes ADD COLUMN applied_config_json TEXT")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_config_apply_status "
        "ON fa_config_versions(apply_status, status)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS fa_control_messages (
          id TEXT PRIMARY KEY,
          device_type TEXT NOT NULL CHECK (device_type IN ('node','runtime')),
          device_id TEXT NOT NULL,
          direction TEXT NOT NULL CHECK (direction IN ('inbound','outbound')),
          message_id TEXT NOT NULL,
          message_type TEXT NOT NULL,
          correlation_id TEXT,
          received_at TEXT NOT NULL,
          response_json TEXT,
          UNIQUE (device_type, device_id, direction, message_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_control_messages_time ON fa_control_messages(received_at)"
    )
    op.execute("PRAGMA user_version = 3")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS idx_control_messages_time")
    op.execute("DROP TABLE IF EXISTS fa_control_messages")
    op.execute("DROP INDEX IF EXISTS idx_config_apply_status")
    # SQLite 3.35+ 支持 DROP COLUMN；旧版本需要重建表，这里按支持版本处理。
    op.execute("ALTER TABLE fa_runtimes DROP COLUMN applied_config_json")
    op.execute("ALTER TABLE fa_config_versions DROP COLUMN applied_config_json")
    op.execute("ALTER TABLE fa_config_versions DROP COLUMN rolled_back_at")
    op.execute("ALTER TABLE fa_config_versions DROP COLUMN applied_at")
    op.execute("ALTER TABLE fa_config_versions DROP COLUMN apply_status")
    op.execute("PRAGMA user_version = 2")
