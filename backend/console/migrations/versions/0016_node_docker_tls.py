"""0016 — Node 上报的 Docker 客户端 TLS 摘要列（v1.2 OBS N1）

Revision ID: 0016_node_docker_tls
Revises: 0015_audit_runtime_id
Create Date: 2026-11-27 (UTC)

设计来源：B2 闭环复验缺陷 N1（``docs/evidence/v12_f1_env/b2_reverify.md`` §3）。

为什么需要新列：Node 的 Docker API 客户端 TLS 状态（``state/enabled/error/degraded/
detail``）此前只存在于 node 容器内的 ``GET /ready``；Console 既未采集也未下发，
``GET /api/v1/nodes`` 出参里只有一个**硬编码**的 ``capabilities`` 列表 —— 无法作为
「Docker 后端就绪」的证据。Node 现在在注册/HELLO/心跳里携带 ``docker_tls`` 摘要，
Console 收敛后落进本列（``console.services.node_telemetry_service``）。

列形态：

- ``docker_tls_json``：**可空** ``jsonb``（ORM 侧 ``JSONText``，PG 渲染 JSONB）。
  历史 Node 与首次心跳前为 SQL NULL，语义是「未上报」，不是「健康」——因此不加
  ``NOT NULL``/默认值，也不需要回填；
- 形状 CHECK：``docker_tls_json IS NULL OR jsonb_typeof(docker_tls_json) = 'object'``。
  与 0001 的 JSON 列口径一致（``jsonb_typeof`` 兜底），防止把数组/标量写进来。

方言口径（v1.1 W4-6）：SQLite 已退役，本迁移只产出 PostgreSQL DDL；
``scripts/sqlite_upgrade/ddl/0016_node_docker_tls.sql`` 是 ``--upgrade-source``
用的 SQLite 等价语句（``ALTER TABLE ... ADD COLUMN`` 可加列但无法追加表级 CHECK，
故冻结链里只有加列 + ``user_version``）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016_node_docker_tls"
down_revision: str | None = "0015_audit_runtime_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE = "fa_nodes"
_COLUMN = "docker_tls_json"
_CHECK = "ck_fa_nodes_docker_tls_object"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column(_COLUMN, postgresql.JSONB(), nullable=True))
    op.create_check_constraint(
        _CHECK, _TABLE, f"{_COLUMN} IS NULL OR jsonb_typeof({_COLUMN}) = 'object'"
    )


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
