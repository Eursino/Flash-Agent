"""0018 — 灰度流水的版本引用改为 SET NULL + 版本号快照（v1.3 方案甲）

Revision ID: 0018_canary_version_snapshot
Revises: 0017_operation_type_provision
Create Date: 2026-11-29 (UTC)

设计来源：``docs/FlashAgent_Requirements_v1.3.md`` §A（人类已确认**方案甲**）。

问题形状：``fa_canary_releases.config_version_id`` 是 ``NOT NULL + ON DELETE RESTRICT``，
于是「凡进过灰度的版本」永远删不掉 —— 即便灰度早已处于终态。方案甲的口径是：

- **历史灰度（终态）保留审计流水**，但不再因其锁死版本实体；
- 版本退役 → 删除时，历史灰度的版本引用由 ``ON DELETE SET NULL`` 置空；
- 同时新增 ``config_version_no`` **版本号快照**（创建灰度时写入），让「置空后的流水」
  仍然可用人类口径说明「当时灰度的是第几版」。

改动：

1. ``config_version_id``：``DROP NOT NULL`` + 外键从 ``RESTRICT`` 换成 ``SET NULL``；
2. 新增 ``config_version_no INTEGER NULL``（可空：0018 之前创建的存量流水按
   ``fa_config_versions.version_no`` 回填；版本已被删的存量行保持 NULL）；
3. 不改任何其它列/索引/行数据（``uq_canary_idempotency`` 等原样保留）。

方言口径（v1.1 W4-6 起 SQLite 运行期退役）：PG 分支是 ALTER TABLE；SQLite 分支按官方
12 步流程重建（只为 ``scripts/migrate_sqlite_to_pg.py --upgrade-source`` 升级 v1.0 存量库
副本保持可执行），与 ``scripts/sqlite_upgrade/ddl/0018_canary_version_snapshot.sql``
逐条相同。

降级：先删掉 ``config_version_id IS NULL`` 的流水（这些行指向的版本已在历史里被删，
无法还原外键），再恢复 ``NOT NULL + RESTRICT`` 并去掉快照列。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0018_canary_version_snapshot"
down_revision: str | None = "0017_operation_type_provision"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE = "fa_canary_releases"
_COLUMN = "config_version_id"
_SNAPSHOT = "config_version_no"
_FK = "fk_fa_canary_releases_config_version"

#: PG：按**定义**匹配并 drop 既有外键（兼容 PG 自动命名与 ORM create_all 两条建库来源）。
_PG_DROP_VERSION_FK = f"""
DO $$
DECLARE
    con record;
BEGIN
    FOR con IN
        SELECT c.conname
        FROM pg_constraint c
        WHERE c.conrelid = to_regclass('{_TABLE}')
          AND c.contype = 'f'
          AND pg_get_constraintdef(c.oid) LIKE '%{_COLUMN}%'
          AND pg_get_constraintdef(c.oid) LIKE '%fa_config_versions%'
    LOOP
        EXECUTE format('ALTER TABLE {_TABLE} DROP CONSTRAINT %I', con.conname);
    END LOOP;
END
$$
"""

_PG_UPGRADE: tuple[str, ...] = (
    _PG_DROP_VERSION_FK,
    f"ALTER TABLE {_TABLE} ALTER COLUMN {_COLUMN} DROP NOT NULL",
    f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_FK} FOREIGN KEY ({_COLUMN})"
    " REFERENCES fa_config_versions(id) ON DELETE SET NULL",
    f"ALTER TABLE {_TABLE} ADD COLUMN {_SNAPSHOT} INTEGER",
    # 存量回填：只填版本仍在的行；版本已删的存量流水保持 NULL（没有可抄的版本号）。
    f"UPDATE {_TABLE} AS c SET {_SNAPSHOT} = v.version_no"
    " FROM fa_config_versions AS v"
    f" WHERE c.{_COLUMN} = v.id AND c.{_SNAPSHOT} IS NULL",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    # 指向已删除版本的流水无法还原外键：降级口径是「丢弃这些孤儿流水」（显式、可审计）。
    f"DELETE FROM {_TABLE} WHERE {_COLUMN} IS NULL",
    _PG_DROP_VERSION_FK,
    f"ALTER TABLE {_TABLE} ALTER COLUMN {_COLUMN} SET NOT NULL",
    f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_FK} FOREIGN KEY ({_COLUMN})"
    " REFERENCES fa_config_versions(id) ON DELETE RESTRICT",
    f"ALTER TABLE {_TABLE} DROP COLUMN {_SNAPSHOT}",
)


#: SQLite：12 步重建。列序/类型/默认值/JSON 校验/外键与 0004 + 0011 的既有形状一致，
#: 只把 ``config_version_id`` 改为可空 SET NULL 并追加 ``config_version_no``。
_SQLITE_CREATE = f"""
CREATE TABLE {_TABLE}__v0018 (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE RESTRICT,
  {_COLUMN} TEXT REFERENCES fa_config_versions(id) ON DELETE SET NULL,
  {_SNAPSHOT} INTEGER,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','pilot_applied','expanding','succeeded','stopped','failed')),
  phase TEXT NOT NULL DEFAULT 'pilot',
  pilot_runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL,
  members_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(members_json)),
  results_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(results_json)),
  batch_size INTEGER NOT NULL DEFAULT 1,
  batches_json TEXT NOT NULL DEFAULT '[]',
  idempotency_key TEXT NOT NULL DEFAULT '',
  stop_reason TEXT,
  created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
"""

_SQLITE_CREATE_OLD = f"""
CREATE TABLE {_TABLE}__v0018 (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES fa_runtime_groups(id) ON DELETE RESTRICT,
  {_COLUMN} TEXT NOT NULL REFERENCES fa_config_versions(id) ON DELETE RESTRICT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','pilot_applied','expanding','succeeded','stopped','failed')),
  phase TEXT NOT NULL DEFAULT 'pilot',
  pilot_runtime_id TEXT REFERENCES fa_runtimes(id) ON DELETE SET NULL,
  members_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(members_json)),
  results_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(results_json)),
  batch_size INTEGER NOT NULL DEFAULT 1,
  batches_json TEXT NOT NULL DEFAULT '[]',
  idempotency_key TEXT NOT NULL DEFAULT '',
  stop_reason TEXT,
  created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
"""

_SQLITE_COPY_UP = (
    f"INSERT INTO {_TABLE}__v0018 (id, group_id, {_COLUMN}, {_SNAPSHOT}, status, phase,"
    " pilot_runtime_id, members_json, results_json, batch_size, batches_json,"
    " idempotency_key, stop_reason, created_by, created_at, updated_at)"
    " SELECT c.id, c.group_id, c.config_version_id, v.version_no, c.status, c.phase,"
    " c.pilot_runtime_id, c.members_json, c.results_json, c.batch_size, c.batches_json,"
    " c.idempotency_key, c.stop_reason, c.created_by, c.created_at, c.updated_at"
    f" FROM {_TABLE} AS c LEFT JOIN fa_config_versions AS v ON c.config_version_id = v.id"
)

_SQLITE_COPY_DOWN = (
    f"INSERT INTO {_TABLE}__v0018 (id, group_id, {_COLUMN}, status, phase,"
    " pilot_runtime_id, members_json, results_json, batch_size, batches_json,"
    " idempotency_key, stop_reason, created_by, created_at, updated_at)"
    f" SELECT id, group_id, config_version_id, status, phase, pilot_runtime_id,"
    " members_json, results_json, batch_size, batches_json, idempotency_key,"
    f" stop_reason, created_by, created_at, updated_at FROM {_TABLE}"
    " WHERE config_version_id IS NOT NULL"
)


def _sqlite_rebuild(create_statement: str, copy_statement: str) -> tuple[str, ...]:
    statements = (
        create_statement,
        copy_statement,
        f"DROP TABLE {_TABLE}",
        f"ALTER TABLE {_TABLE}__v0018 RENAME TO {_TABLE}",
        f"CREATE INDEX IF NOT EXISTS idx_canary_group ON {_TABLE} (group_id,created_at)",
        f"CREATE INDEX IF NOT EXISTS idx_canary_status ON {_TABLE} (status,updated_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_canary_idempotency"
        f" ON {_TABLE} (created_by, idempotency_key) WHERE idempotency_key <> ''",
    )
    # 与 scripts/sqlite_upgrade/ddl/0018_*.sql 逐条逐字相同（首尾空白由生成/测试归一）。
    return tuple(item.strip() for item in statements)


_SQLITE_UPGRADE: tuple[str, ...] = _sqlite_rebuild(_SQLITE_CREATE, _SQLITE_COPY_UP)
_SQLITE_DOWNGRADE: tuple[str, ...] = _sqlite_rebuild(_SQLITE_CREATE_OLD, _SQLITE_COPY_DOWN)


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
