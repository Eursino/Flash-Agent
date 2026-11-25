"""结构对账：Alembic head（flashagent_mig_check）vs 权威草案（flashagent_schema_check）。

比对口径（与 G5-prep `structural_diff.py` 一致）：
  1. 表名集合（public schema，`fa_` 前缀，排除 alembic_version）；
  2. 每表列名 + 数据类型（information_schema.columns）；
  3. 显式索引名集合（pg_indexes，按表分组）。
C 段可选对象（fa_shared_memory + 其 2 个索引）与审计触发器单独登记，不算漂移。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg

from pg_common import DRAFT_DB, MIG_DB, PROJECT, conn_kwargs, load_env, write_json

OPTIONAL_TABLES = {"fa_shared_memory"}
OPTIONAL_INDEXES = {"idx_shared_memory_scope", "idx_shared_memory_expiry"}


def snapshot(dbname: str, env: dict[str, str]) -> dict:
    with psycopg.connect(**conn_kwargs(env, dbname)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='public' AND table_name LIKE 'fa\\_%' ORDER BY 1"
            )
            tables = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT table_name, column_name, data_type, udt_name, is_nullable "
                "FROM information_schema.columns WHERE table_schema='public' "
                "AND table_name LIKE 'fa\\_%' ORDER BY table_name, ordinal_position"
            )
            columns = {
                f"{table}.{col}": {
                    "data_type": dtype,
                    "udt_name": udt,
                    "nullable": nullable == "YES",
                }
                for table, col, dtype, udt, nullable in cur.fetchall()
            }
            cur.execute(
                "SELECT tablename, indexname FROM pg_indexes "
                "WHERE schemaname='public' ORDER BY tablename, indexname"
            )
            indexes: dict[str, list[str]] = {}
            for table, index in cur.fetchall():
                indexes.setdefault(table, []).append(index)
            cur.execute(
                "SELECT conrelid::regclass::text, conname, contype FROM pg_constraint "
                "WHERE connamespace='public'::regnamespace ORDER BY 1,2"
            )
            constraints: dict[str, list[str]] = {}
            for table, name, ctype in cur.fetchall():
                constraints.setdefault(table, []).append(f"{name}:{ctype}")
    return {
        "tables": tables,
        "columns": columns,
        "indexes": indexes,
        "constraints": constraints,
    }


env = load_env()
mig = snapshot(MIG_DB, env)
draft = snapshot(DRAFT_DB, env)

mig_tables = set(mig["tables"])
draft_tables = set(draft["tables"]) - OPTIONAL_TABLES

tables_missing_in_mig = sorted(draft_tables - mig_tables)
tables_missing_in_draft = sorted(mig_tables - draft_tables)

mig_cols = set(mig["columns"])
draft_cols = {
    key: value
    for key, value in draft["columns"].items()
    if key.split(".", 1)[0] not in OPTIONAL_TABLES
}

cols_missing_in_mig = sorted(set(draft_cols) - mig_cols)
cols_missing_in_draft = sorted(mig_cols - set(draft_cols))
col_type_mismatch = {
    key: {"migration": mig["columns"][key], "draft": draft_cols[key]}
    for key in sorted(mig_cols & set(draft_cols))
    if mig["columns"][key]["data_type"] != draft_cols[key]["data_type"]
    or mig["columns"][key]["udt_name"] != draft_cols[key]["udt_name"]
}

mig_indexes = {
    idx for idxs in mig["indexes"].values() for idx in idxs
}
draft_indexes = {
    idx
    for table, idxs in draft["indexes"].items()
    if table not in OPTIONAL_TABLES
    for idx in idxs
} - OPTIONAL_INDEXES
# alembic_version 是迁移账本表（PG 草案不包含），其主键索引不属于 schema 漂移。
mig_indexes = {idx for idx in mig_indexes if not idx.startswith("alembic_version")}
indexes_missing_in_mig = sorted(draft_indexes - mig_indexes)
indexes_missing_in_draft = sorted(mig_indexes - draft_indexes)

mig_constraints = {
    c
    for table, cs in mig["constraints"].items()
    if table != "alembic_version"
    for c in cs
}
draft_constraints = {
    c
    for table, cs in draft["constraints"].items()
    if table not in OPTIONAL_TABLES
    for c in cs
} - OPTIONAL_INDEXES
constraints_missing_in_mig = sorted(draft_constraints - mig_constraints)
constraints_missing_in_draft = sorted(mig_constraints - draft_constraints)

payload = {
    "migration_db": MIG_DB,
    "draft_db": DRAFT_DB,
    "draft_schema_file": str(PROJECT / "docs" / "schema_postgres_v1.1.sql"),
    "counts": {
        "migration_tables": len(mig_tables),
        "draft_tables_core": len(draft_tables),
        "draft_tables_including_optional": len(draft["tables"]),
        "migration_columns": len(mig_cols),
        "draft_columns_core": len(draft_cols),
        "migration_index_objects": len(mig_indexes),
        "draft_index_objects_core": len(draft_indexes),
        "migration_constraints": len(mig_constraints),
        "draft_constraints_core": len(draft_constraints),
    },
    "excluded_optional_objects": sorted(OPTIONAL_TABLES | set(OPTIONAL_INDEXES)),
    "tables_missing_in_migration": tables_missing_in_mig,
    "tables_missing_in_draft": tables_missing_in_draft,
    "columns_missing_in_migration": cols_missing_in_mig,
    "columns_missing_in_draft": cols_missing_in_draft,
    "column_type_mismatch": col_type_mismatch,
    "indexes_missing_in_migration": indexes_missing_in_mig,
    "indexes_missing_in_draft": indexes_missing_in_draft,
    "constraints_missing_in_migration": constraints_missing_in_mig,
    "constraints_missing_in_draft": constraints_missing_in_draft,
    "migration_only_constraints_detail": sorted(mig_constraints - draft_constraints),
    "drift_free": not (
        tables_missing_in_mig
        or tables_missing_in_draft
        or cols_missing_in_mig
        or cols_missing_in_draft
        or col_type_mismatch
        or indexes_missing_in_mig
        or indexes_missing_in_draft
    ),
}
write_json("structural_diff.json", payload)
print(
    "tables mig={} draft_core={} | columns mig={} draft_core={} | indexes mig={} draft_core={}".format(
        len(mig_tables),
        len(draft_tables),
        len(mig_cols),
        len(draft_cols),
        len(mig_indexes),
        len(draft_indexes),
    )
)
print("drift_free =", payload["drift_free"])
for key in (
    "tables_missing_in_migration",
    "tables_missing_in_draft",
    "columns_missing_in_migration",
    "columns_missing_in_draft",
    "indexes_missing_in_migration",
    "indexes_missing_in_draft",
    "column_type_mismatch",
):
    if payload[key]:
        print(key, "=", payload[key])
sys.exit(0 if payload["drift_free"] else 1)
