"""0017 — ``fa_operations.operation_type`` CHECK 增 provision/deprovision（v1.2 F1 W2-1）

Revision ID: 0017_operation_type_provision
Revises: 0016_node_docker_tls
Create Date: 2026-11-27 (UTC)

设计来源：``docs/design/v1.2/01_node_provisioning.md`` §4.1/§4.3 与
``docs/design/v1.2/03_rollout_and_tasks.md`` W2-1。F1 把 Node 侧的容器编排复用既有
``NODE_OPERATION`` 信封，只扩展 ``operation_type`` 取值（不新增信封类型、不动线协议
版本）：旧 Node 收到未知类型会以既有 ``COMMAND_REJECTED`` 明确拒绝，Console 据此降级。

改动**只**是 CHECK 约束的取值集合：

- 升级：追加 ``provision`` / ``deprovision``；
- 降级：恢复 0001 的 8 个取值（其余列、索引、外键、行数据一律不动）。

双方言可执行
------------

- **PostgreSQL**：``ALTER TABLE ... DROP CONSTRAINT`` + ``ADD CONSTRAINT``。0001 内联
  CHECK 在 PG 上由服务端自动命名为 ``fa_operations_operation_type_check``（本卡在真实
  PG16 实测），而 ORM 侧（``console/db/models.py``）叫 ``ck_fa_operations_type`` ——
  为兼容「迁移建库」与「``create_all`` 建库」两条来源，drop 走**按定义匹配的动态
  SQL**（``pg_get_constraintdef LIKE '%operation_type%'``），不写死任何一个名字；
  ``to_regclass('fa_operations')`` 按 ``search_path`` 解析，PG 矩阵的隔离 schema 同样正确。
- **SQLite**：SQLite 不支持修改既有 CHECK，按官方 12 步流程重建表（新建同构表 →
  逐列拷贝 → DROP 旧表 → RENAME → 重建两条索引）。SQLite 运行期已在 v1.1 W4-6 退役，
  这里的分支只为 ``scripts/sqlite_upgrade``（``--upgrade-source`` 升级 v1.0 存量库副本）
  保持可执行，故本模块**不在** ``tests/test_migration_dialects.py`` 的
  ``DIALECT_MODULES``（0001–0012 冻结快照）里。

编号说明：v1.2 设计文档写「迁移 0015」，但 0015 已被审计 W1-4
（``0015_audit_runtime_id``）占用；合入 main 时 N1 的 ``0016_node_docker_tls``
已占 0016，故本 revision 顺延为 **0017**，``down_revision`` 指向
``0016_node_docker_tls``，保持单 head（``alembic heads`` == ``0017_operation_type_provision``）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0017_operation_type_provision"
down_revision: str | None = "0016_node_docker_tls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE = "fa_operations"
_CONSTRAINT = "ck_fa_operations_type"

#: 0001 建立的取值集合（降级目标，逐字保持）
_OLD_TYPES: tuple[str, ...] = (
    "config_apply",
    "config_rollback",
    "restart",
    "start",
    "stop",
    "recreate",
    "upgrade",
    "rollback",
)
#: F1 新增的两个取值（升级目标）
_NEW_TYPES: tuple[str, ...] = _OLD_TYPES + ("provision", "deprovision")


def _check_expression(types: Sequence[str]) -> str:
    values = ",".join(f"'{item}'" for item in types)
    return f"operation_type IN ({values})"


#: PG：按约束定义匹配并 drop（兼容自动命名与 ORM 命名两种建库来源）。
_PG_DROP_OPERATION_TYPE_CHECKS = f"""
DO $$
DECLARE
    con record;
BEGIN
    FOR con IN
        SELECT c.conname
        FROM pg_constraint c
        WHERE c.conrelid = to_regclass('{_TABLE}')
          AND c.contype = 'c'
          AND pg_get_constraintdef(c.oid) LIKE '%operation_type%'
    LOOP
        EXECUTE format('ALTER TABLE {_TABLE} DROP CONSTRAINT %I', con.conname);
    END LOOP;
END
$$
"""

_PG_UPGRADE: tuple[str, ...] = (
    _PG_DROP_OPERATION_TYPE_CHECKS,
    f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} "
    f"CHECK ({_check_expression(_NEW_TYPES)})",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    _PG_DROP_OPERATION_TYPE_CHECKS,
    f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} "
    f"CHECK ({_check_expression(_OLD_TYPES)})",
)


#: SQLite：12 步重建。除 ``operation_type`` 的 CHECK 取值外，列序/类型/默认值/JSON
#: 校验/外键/唯一约束与 0001 完全一致（``json_valid`` 是 SQLite 侧的既有 JSON 形状门禁）。
_SQLITE_CREATE = f"""
CREATE TABLE {_TABLE}__v0017 (
  id TEXT PRIMARY KEY,
  runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE RESTRICT,
  node_id TEXT REFERENCES fa_nodes(id) ON DELETE RESTRICT,
  operation_type TEXT NOT NULL CHECK ({_check_expression(_NEW_TYPES)}),
  idempotency_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','accepted','running','succeeded','failed','timed_out','cancelled','unknown','reconcile_required')),
  phase TEXT NOT NULL DEFAULT '',
  requested_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
  request_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(request_json)),
  result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  error_code TEXT,
  error_message TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  UNIQUE(requested_by,idempotency_key)
)
"""

_SQLITE_CREATE_OLD = _SQLITE_CREATE.replace(
    _check_expression(_NEW_TYPES), _check_expression(_OLD_TYPES)
)

_SQLITE_COPY = (
    f"INSERT INTO {_TABLE}__v0017 (id, runtime_id, node_id, operation_type,"
    " idempotency_key, status, phase, requested_by, request_json, result_json,"
    " error_code, error_message, created_at, started_at, finished_at)"
    f" SELECT id, runtime_id, node_id, operation_type, idempotency_key, status,"
    " phase, requested_by, request_json, result_json, error_code, error_message,"
    f" created_at, started_at, finished_at FROM {_TABLE}"
)


def _sqlite_rebuild(create_statement: str) -> tuple[str, ...]:
    statements = (
        create_statement,
        _SQLITE_COPY,
        f"DROP TABLE {_TABLE}",
        f"ALTER TABLE {_TABLE}__v0017 RENAME TO {_TABLE}",
        f"CREATE INDEX IF NOT EXISTS idx_operation_status ON {_TABLE} (status,created_at)",
        f"CREATE INDEX IF NOT EXISTS idx_operation_runtime ON {_TABLE} (runtime_id,created_at)",
    )
    # 与 scripts/sqlite_upgrade/ddl/0017_*.sql 逐条逐字相同（首尾空白由测试归一，这里
    # 直接产出归一后的语句，避免两处 DDL 因空白差异漂移）。
    return tuple(item.strip() for item in statements)


_SQLITE_UPGRADE: tuple[str, ...] = _sqlite_rebuild(_SQLITE_CREATE)
_SQLITE_DOWNGRADE: tuple[str, ...] = _sqlite_rebuild(_SQLITE_CREATE_OLD)


def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


def upgrade() -> None:
    statements = _SQLITE_UPGRADE if _is_sqlite() else _PG_UPGRADE
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = _SQLITE_DOWNGRADE if _is_sqlite() else _PG_DOWNGRADE
    for statement in statements:
        op.execute(statement)
