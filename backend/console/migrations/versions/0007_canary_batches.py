"""0007 — 灰度批次流水与批量粒度（CFG-008）

Revision ID: 0007_canary_batches
Revises: 0006_channel_runtime_scope
Create Date: 2026-11-24 (UTC)

CFG-008 要求「1 台试点 → 按分组批量扩大 → 全量」，且每阶段状态/进度可查、
失败停止时能看到失败 Runtime 与差异。0004 的 ``fa_canary_releases`` 只记录
逐台 results，缺少：

1. ``batch_size``：扩大阶段每批的成员数（1 = 逐台扩大；>1 = 分组批量）；
2. ``batches_json``：批次流水（seq / phase / runtime_ids / status / 起止时间 /
   stop_reason）—— 进度与「哪一批被停下」的权威来源，追加式，不回改历史批次。

只做 ADD COLUMN，不改写 0004 建立的 DDL 与既有行；存量灰度记录的回填值为
``batch_size=1`` / ``batches_json='[]'``（既有记录的扩大行为本就是一次性全量，
不伪造历史批次）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0007_canary_batches"
down_revision: str | None = "0006_channel_runtime_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE fa_canary_releases ADD COLUMN batch_size INTEGER NOT NULL DEFAULT 1"
    )
    op.execute(
        "ALTER TABLE fa_canary_releases ADD COLUMN batches_json TEXT NOT NULL DEFAULT '[]'"
    )
    op.execute("PRAGMA user_version = 7")


def downgrade() -> None:
    op.execute("ALTER TABLE fa_canary_releases DROP COLUMN batches_json")
    op.execute("ALTER TABLE fa_canary_releases DROP COLUMN batch_size")
    op.execute("PRAGMA user_version = 6")
