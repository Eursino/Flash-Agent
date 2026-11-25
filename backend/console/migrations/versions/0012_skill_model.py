"""0012 — Skill 资源独立化：六表数据面（D1=A / v1.1 W1-1）

Revision ID: 0012_skill_model
Revises: 0011_canary_batches
Create Date: 2026-11-25 (UTC)

设计来源：`docs/design/v1.1/02_skill_model.md` §4.1–§4.3 与
`docs/schema_postgres_v1.1.sql` B 段（PostgreSQL 权威 DDL）。

为什么需要这六张表：现状 Skill 只是 ``fa_profile_artifacts`` 里 ``kind='SKILL'``
的按路径版本行，天然绑定单个 profile、每个文件各自有版本、没有整体版本/元数据/
依赖/使用面。本迁移把技能升级为全局一级资源：

``fa_skills``                    技能库（``name`` 全局唯一，首次发布后不可改名）
   └── ``fa_skill_versions``     不可变版本（draft → published → revoked）
         ├── ``fa_skill_files``  版本文件集（``rel_path`` 相对技能根，不含 skills/ 前缀）
         └── ``fa_skill_dependencies`` 技能依赖（已发布、无环、风险传递）
``fa_skill_bindings``            Profile × Skill 挂载（有序、可 pinned/follow_published）
``fa_config_skill_snapshots``    配置版本 → 技能版本的使用面快照（发布期固化）

双方言规则（D1=A：PG 唯一目标后端，SQLite 过渡期仅供参考回归）：
本迁移按 ``01_postgresql_migration.md`` §5.3 书写 —— 全部语句由 ``_ddl_statements()``
按 ``bind.dialect.name`` 分支产出：
  * SQLite 分支保持 v1.0 基线风格（``TEXT`` + ``json_valid(...)`` CHECK + ``PRAGMA
    user_version``），只服务过渡期回归套件；
  * PostgreSQL 分支使用 ``JSONB`` + ``jsonb_typeof(...)`` CHECK，不写 ``user_version``
    （``alembic_version`` 是唯一事实源）。
六张表没有自增列，因此不涉及 ``IDENTITY`` 差异；全部 ID 由应用生成（UUID/ULID）、
时间字段为 UTC RFC3339 文本 —— 与既有 25 张表口径一致。

不变量（DDL 级最后防线，服务层另有校验）：
  * 已发布版本不可变：``published`` ⇔ ``published_at IS NOT NULL``；
  * 版本文件数 ≤64、单文件 ≤256KB、版本总量 ≤2MiB；
  * 挂载策略 ``pinned`` 必须带 ``pinned_version_id``；``pinned_version_id IS NULL``
    等价于 ``follow_published``（默认跟随最新已发布版），草稿版本不得被绑定；
  * 同一 profile 内同一技能只能挂载一次（``UNIQUE(profile_id, skill_id)``）；
  * 技能/版本/文件一律 ``ON DELETE RESTRICT``（下架用 ``status=archived`` /
    ``revoked``，审计历史不物理删除）；profile 删除级联清理挂载；
  * 快照表随配置版本级联删除（配置版本不可变，快照只是其索引）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0012_skill_model"
down_revision: str | None = "0011_canary_batches"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: 本迁移创建的表（依赖顺序：被引用者在前，PG 外键要求如此）
_TABLES: tuple[str, ...] = (
    "fa_skills",
    "fa_skill_versions",
    "fa_skill_files",
    "fa_skill_dependencies",
    "fa_skill_bindings",
    "fa_config_skill_snapshots",
)

#: 本迁移创建的索引（降级时先删索引再删表）
_INDEXES: tuple[str, ...] = (
    "idx_skills_status",
    "idx_skill_versions_status",
    "idx_skill_files_version",
    "idx_skill_bindings_profile",
    "idx_config_skill_snapshots_skill",
)


def _labels_json_column(dialect: str) -> str:
    """``fa_skills.labels_json``：JSON 数组（双方言）。

    SQLite 保持既有基线风格（``TEXT`` + ``json_valid``）；PostgreSQL 用 ``JSONB``
    + ``jsonb_typeof``（``01`` §5.4 列级语义：数组语义的 JSON 列）。
    """
    if dialect == _POSTGRES:
        return (
            "labels_json JSONB NOT NULL DEFAULT '[]'::jsonb"
            " CHECK (jsonb_typeof(labels_json) = 'array')"
        )
    return "labels_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(labels_json))"


def _ddl_statements(dialect: str) -> list[str]:
    """按方言产出建表/建索引语句（供 upgrade 与静态对照探针共用）。"""
    labels = _labels_json_column(dialect)
    return [
        # ---- 1. 技能库 ----------------------------------------------------
        (
            "CREATE TABLE fa_skills ("
            " id TEXT PRIMARY KEY,"
            " name TEXT NOT NULL UNIQUE,"
            " display_name TEXT NOT NULL DEFAULT '',"
            " description TEXT NOT NULL DEFAULT '',"
            " risk_level TEXT NOT NULL DEFAULT 'read_only'"
            " CHECK (risk_level IN ('read_only','business_write','privileged')),"
            " status TEXT NOT NULL DEFAULT 'active'"
            " CHECK (status IN ('active','deprecated','archived')),"
            f" {labels},"
            " owner_id TEXT REFERENCES fa_users(id) ON DELETE SET NULL,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL"
            ")"
        ),
        "CREATE INDEX idx_skills_status ON fa_skills (status, updated_at)",
        # ---- 2. 技能版本（不可变） -----------------------------------------
        (
            "CREATE TABLE fa_skill_versions ("
            " id TEXT PRIMARY KEY,"
            " skill_id TEXT NOT NULL REFERENCES fa_skills(id) ON DELETE RESTRICT,"
            " version INTEGER NOT NULL CHECK (version >= 1),"
            " status TEXT NOT NULL DEFAULT 'draft'"
            " CHECK (status IN ('draft','published','revoked')),"
            " entry_rel_path TEXT NOT NULL DEFAULT 'SKILL.md',"
            " manifest_sha256 TEXT NOT NULL DEFAULT '',"
            " file_count INTEGER NOT NULL DEFAULT 0"
            " CHECK (file_count >= 0 AND file_count <= 64),"
            " total_bytes INTEGER NOT NULL DEFAULT 0"
            " CHECK (total_bytes >= 0 AND total_bytes <= 2097152),"
            " changelog TEXT NOT NULL DEFAULT '',"
            " based_on_version INTEGER,"
            " created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,"
            " created_at TEXT NOT NULL,"
            " published_at TEXT,"
            " revoked_at TEXT,"
            " UNIQUE (skill_id, version),"
            " CHECK ((status = 'published') = (published_at IS NOT NULL))"
            ")"
        ),
        (
            "CREATE INDEX idx_skill_versions_status"
            " ON fa_skill_versions (skill_id, status, version)"
        ),
        # ---- 3. 版本文件集 -------------------------------------------------
        (
            "CREATE TABLE fa_skill_files ("
            " id TEXT PRIMARY KEY,"
            " skill_version_id TEXT NOT NULL"
            " REFERENCES fa_skill_versions(id) ON DELETE RESTRICT,"
            " rel_path TEXT NOT NULL,"
            " sha256 TEXT NOT NULL,"
            " body TEXT NOT NULL,"
            " size_bytes INTEGER NOT NULL"
            " CHECK (size_bytes >= 0 AND size_bytes <= 262144),"
            " content_kind TEXT NOT NULL"
            " CHECK (content_kind IN ('doc','script','asset')),"
            " UNIQUE (skill_version_id, rel_path)"
            ")"
        ),
        "CREATE INDEX idx_skill_files_version ON fa_skill_files (skill_version_id)",
        # ---- 4. 技能依赖 ---------------------------------------------------
        (
            "CREATE TABLE fa_skill_dependencies ("
            " id TEXT PRIMARY KEY,"
            " skill_version_id TEXT NOT NULL"
            " REFERENCES fa_skill_versions(id) ON DELETE RESTRICT,"
            " depends_on_skill_id TEXT NOT NULL"
            " REFERENCES fa_skills(id) ON DELETE RESTRICT,"
            " version_constraint TEXT NOT NULL,"
            " optional INTEGER NOT NULL DEFAULT 0 CHECK (optional IN (0,1)),"
            " UNIQUE (skill_version_id, depends_on_skill_id)"
            ")"
        ),
        # ---- 5. Profile 挂载 -----------------------------------------------
        (
            "CREATE TABLE fa_skill_bindings ("
            " id TEXT PRIMARY KEY,"
            " profile_id TEXT NOT NULL"
            " REFERENCES fa_profiles(id) ON DELETE CASCADE,"
            " skill_id TEXT NOT NULL REFERENCES fa_skills(id) ON DELETE RESTRICT,"
            " version_policy TEXT NOT NULL DEFAULT 'pinned'"
            " CHECK (version_policy IN ('pinned','follow_published')),"
            " pinned_version_id TEXT"
            " REFERENCES fa_skill_versions(id) ON DELETE SET NULL,"
            " priority INTEGER NOT NULL DEFAULT 100,"
            " enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),"
            " created_by TEXT REFERENCES fa_users(id) ON DELETE SET NULL,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " UNIQUE (profile_id, skill_id),"
            " CHECK (version_policy <> 'pinned' OR pinned_version_id IS NOT NULL)"
            ")"
        ),
        (
            "CREATE INDEX idx_skill_bindings_profile"
            " ON fa_skill_bindings (profile_id, priority)"
        ),
        # ---- 6. 配置版本技能快照（使用面） ----------------------------------
        (
            "CREATE TABLE fa_config_skill_snapshots ("
            " config_version_id TEXT NOT NULL"
            " REFERENCES fa_config_versions(id) ON DELETE CASCADE,"
            " skill_id TEXT NOT NULL,"
            " skill_version_id TEXT NOT NULL,"
            " manifest_sha256 TEXT NOT NULL,"
            " resolved_at TEXT NOT NULL,"
            " PRIMARY KEY (config_version_id, skill_id)"
            ")"
        ),
        (
            "CREATE INDEX idx_config_skill_snapshots_skill"
            " ON fa_config_skill_snapshots (skill_id, skill_version_id)"
        ),
    ]


def _drop_statements() -> list[str]:
    """降级语句：先索引后表，表顺序与依赖相反。"""
    statements = [f"DROP INDEX IF EXISTS {name}" for name in _INDEXES]
    statements += [f"DROP TABLE IF EXISTS {name}" for name in reversed(_TABLES)]
    return statements


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    for statement in _ddl_statements(dialect):
        op.execute(statement)
    if dialect == _SQLITE:
        # 过渡期 SQLite 回归：user_version 跟随 head（0011 → 0012）。
        # PostgreSQL 不写 user_version —— alembic_version 是唯一事实源。
        op.execute("PRAGMA user_version = 12")


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    for statement in _drop_statements():
        op.execute(statement)
    if dialect == _SQLITE:
        op.execute("PRAGMA user_version = 11")
