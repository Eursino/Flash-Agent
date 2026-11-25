"""0013 — 配置发布 privileged 技能确认（ack）列（v1.1 W2-2）

Revision ID: 0013_config_skill_ack
Revises: 0012_skill_model
Create Date: 2026-11-25 (UTC)

设计来源：`docs/design/v1.1/02_skill_model.md` §5.3 第 4/5 点。

配置发布是技能解析的唯一写点。当挂载技能含 ``privileged``（风险级别为 privileged
或版本含脚本）时，发布必须显式 ``acknowledge_privileged_skills=true``，否则
``409 SKILL_PRIVILEGED_ACK_REQUIRED``。确认结果记在 Console 列、**不进线协议**
（ADR-002：``body.profile`` 与 Runtime 1.0 零变更）：

``privileged_ack_by``      确认人 user id（可空：无 privileged 技能的版本不写）
``privileged_ack_at``      确认时间（UTC RFC3339 文本）
``privileged_ack_sha256``  本次解析到的 privileged 技能集摘要
                           （``skill_id`` + ``version_id`` + ``manifest_sha256`` 排序后
                           sha256）—— 技能换版本/换实现会改变摘要，确认范围可复核

为什么是三列 TEXT 而不是一个 JSON 列：ack 只是审计元数据（不参与查询/索引），
与既有 ``fa_config_versions.applied_config_json`` 同口径；避免为一次确认引入
JSON 列的双方言（SQLite ``json_valid`` / PG ``jsonb``）语义与迁移映射成本。

双方言规则（`01_postgresql_migration.md` §5.3）：只使用 ``op.add_column`` +
``sa.Text`` 这类方言无关 API，不加 ``PRAGMA`` / ``json_valid`` / 原生 SQL；可空列
不需要默认值回填，PostgreSQL 上可直接在存量表上执行，降级逐列 drop。

方言口径（v1.1 W4-6）：SQLite 已退役，本迁移不再有 ``PRAGMA user_version`` 分支；
版本事实源是 ``alembic_version``。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_config_skill_ack"
down_revision: str | None = "0012_skill_model"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE = "fa_config_versions"

#: 本迁移新增的列（顺序即添加/删除顺序；全部可空，无默认值）
_COLUMNS: tuple[str, ...] = (
    "privileged_ack_by",
    "privileged_ack_at",
    "privileged_ack_sha256",
)


def upgrade() -> None:
    for column in _COLUMNS:
        op.add_column(_TABLE, sa.Column(column, sa.Text(), nullable=True))


def downgrade() -> None:
    for column in reversed(_COLUMNS):
        op.drop_column(_TABLE, column)
