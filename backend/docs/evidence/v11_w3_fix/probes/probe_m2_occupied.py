"""m-2 证据：PG 恢复前的「非空库」判定是否覆盖非 ``fa_`` 对象（baseline vs fix）。

在隔离 schema 里造**只含非 fa_ 对象**的目标（表 / 序列 / 枚举类型），比较：

- baseline 判定（``table_name LIKE 'fa\\_%'``，逐字取自 036dbb8 的 backup.py:530-549）→ 0 行；
- fix 判定（``_occupied_objects`` + ``_reject_occupied_target``）→ 命中并**恢复前拒绝**。
"""

from __future__ import annotations

import os
from typing import Any

from _probe_common import TREE, isolated_schema, migrate, schema_url, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
os.environ.setdefault("FA_ALLOW_INSECURE_PG", "1")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from console.db import backup as backup_module  # noqa: E402
from console.db.backup import BackupError  # noqa: E402

CASE = "m2_occupied_objects"

#: 036dbb8（baseline）里恢复前的非空判定语句，逐字保留用于 before 对照
OLD_QUERY = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = 'public' AND table_name LIKE 'fa\\_%'"
)
OLD_QUERY_SCHEMA = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = :schema AND table_name LIKE 'fa\\_%'"
)


def _old_style_count(conn, schema: str) -> int:  # noqa: ANN001
    """把 baseline 的 public 硬编码换成隔离 schema，语义保持一致。"""
    return len(list(conn.execute(text(OLD_QUERY_SCHEMA), {"schema": schema})))


def main() -> dict[str, Any]:
    payload: dict[str, Any] = {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "baseline_query_is_public_only": OLD_QUERY,
        "product_helper_present": hasattr(backup_module, "_occupied_objects"),
    }

    with isolated_schema("w3fix_m2") as schema:
        url = schema_url(schema)
        migrate(url, "head")
        # 只留非 fa_ 对象：删掉迁移建的全部 fa_ 表/序列（模拟「非空库但不是 fa_ 前缀」）
        with create_engine(url, poolclass=NullPool).begin() as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = :schema AND table_name LIKE 'fa\\_%'"
                    ),
                    {"schema": schema},
                )
            ]
            for table in tables:
                conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{schema}"."{table}" CASCADE')
            conn.exec_driver_sql(f'CREATE TABLE "{schema}".stranger_table (id integer)')
            conn.exec_driver_sql(f'CREATE SEQUENCE "{schema}".stranger_seq')
            conn.exec_driver_sql(f"CREATE TYPE \"{schema}\".stranger_enum AS ENUM ('a','b')")

        engine = create_engine(url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                payload["baseline_nonempty_rows"] = _old_style_count(conn, schema)
                payload["baseline_would_reject"] = payload["baseline_nonempty_rows"] > 0
                if hasattr(backup_module, "_occupied_objects"):
                    occupied = backup_module._occupied_objects(conn, schema=schema)
                    payload["fix_occupied"] = occupied
                    try:
                        backup_module._reject_occupied_target("probe_target", occupied)
                    except BackupError as exc:
                        payload["fix_would_reject"] = True
                        payload["fix_reject_message"] = str(exc)
                    else:
                        payload["fix_would_reject"] = False
        finally:
            engine.dispose()

    return payload


if __name__ == "__main__":
    data = main()
    path = write_json(f"{CASE}_{LABEL}.json", data)
    print(
        f"[probe] {CASE} {LABEL}: baseline_rows={data['baseline_nonempty_rows']} "
        f"fix_reject={data.get('fix_would_reject')} -> {path}"
    )
