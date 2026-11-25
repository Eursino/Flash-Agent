"""0011 — 灰度批次流水、批量粒度与幂等键（CFG-008）

Revision ID: 0011_canary_batches
Revises: 0010_config_apply_retry
Create Date: 2026-11-24 (UTC)

CFG-008 要求「1 台试点 → 按分组批量扩大 → 全量」，且每阶段状态/进度可查、
失败停止时能看到失败 Runtime 与差异。0004 的 ``fa_canary_releases`` 只记录
逐台 results，缺少：

1. ``batch_size``：扩大阶段每批的成员数（1 = 逐台扩大；>1 = 分组批量）；
2. ``batches_json``：批次流水（seq / phase / runtime_ids / status / 起止时间 /
   stop_reason）—— 进度与「哪一批被停下」的权威来源，追加式，不回改历史批次；
3. ``idempotency_key``：灰度创建的幂等键。``(created_by, idempotency_key)`` 唯一
   （**部分索引**，空键不约束），重复提交同一 Idempotency-Key 返回同一条灰度，
   不会建出两条互相踩 desired 的 pending 灰度。

只做 ADD COLUMN + 一条部分唯一索引，不改写 0004 建立的 DDL 与既有行；存量灰度
记录的回填值为 ``batch_size=1`` / ``batches_json='[]'`` / ``idempotency_key=''``
（既有记录的扩大行为本就是一次性全量，不伪造历史批次）。

编号说明：CFG-008 开发期本迁移原为 ``0007_canary_batches``，先后与 SEC-007 的
``0007_confirmations``、CM-006 的 ``0008_runtime_tags``、AUD-005/CM-003 的
``0009_runtime_tag_lower_index``/``0010_config_apply_retry`` 撞号；统一合并时
（lead）重编号为 0011（``down_revision = 0010_config_apply_retry``），保持单 head。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0011_canary_batches"
down_revision: str | None = "0010_config_apply_retry"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: PostgreSQL 分支（v1.1 W3-3）：`batches_json` 为批次流水数组 → JSONB + 'array'；
#: 部分唯一索引语义双方言一致（空幂等键不约束）。
_PG_UPGRADE: tuple[str, ...] = (
    "ALTER TABLE fa_canary_releases ADD COLUMN batch_size INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE fa_canary_releases ADD COLUMN batches_json JSONB NOT NULL "
    "DEFAULT '[]'::jsonb CHECK (jsonb_typeof(batches_json) = 'array')",
    "ALTER TABLE fa_canary_releases ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_canary_idempotency"
    " ON fa_canary_releases (created_by, idempotency_key)"
    " WHERE idempotency_key <> ''",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "DROP INDEX IF EXISTS uq_canary_idempotency",
    "ALTER TABLE fa_canary_releases DROP COLUMN idempotency_key",
    "ALTER TABLE fa_canary_releases DROP COLUMN batches_json",
    "ALTER TABLE fa_canary_releases DROP COLUMN batch_size",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        "ALTER TABLE fa_canary_releases ADD COLUMN batch_size INTEGER NOT NULL DEFAULT 1"
    )
    op.execute(
        "ALTER TABLE fa_canary_releases ADD COLUMN batches_json TEXT NOT NULL DEFAULT '[]'"
    )
    op.execute(
        "ALTER TABLE fa_canary_releases ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_canary_idempotency"
        " ON fa_canary_releases (created_by, idempotency_key)"
        " WHERE idempotency_key <> ''"
    )
    # 0009(标签表达式索引) → 0010(配置重试账本) → 本迁移是 head：user_version 跟随 head。
    op.execute("PRAGMA user_version = 11")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("DROP INDEX IF EXISTS uq_canary_idempotency")
    op.execute("ALTER TABLE fa_canary_releases DROP COLUMN idempotency_key")
    op.execute("ALTER TABLE fa_canary_releases DROP COLUMN batches_json")
    op.execute("ALTER TABLE fa_canary_releases DROP COLUMN batch_size")
    op.execute("PRAGMA user_version = 10")
