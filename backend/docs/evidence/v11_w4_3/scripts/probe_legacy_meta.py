"""W4-3 MINOR 前/后对照探针：旧版 ``_migrate_run``（无 source_head 列）。

用法：WT=<worktree> SCHEMA=<name> FA_TEST_PG_URL=... python probe_legacy_meta.py
不打印任何口令（URL 只在本进程内使用）。
"""

from __future__ import annotations

import importlib.util
import os
import sys
import urllib.parse
from pathlib import Path

from sqlalchemy.engine import make_url

WT = Path(os.environ["WT"])
SCHEMA = os.environ["SCHEMA"]
RAW = os.environ["FA_TEST_PG_URL"]
url = make_url(RAW)


def kwargs(schema: str) -> dict:
    return {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": url.database,
        "options": f"-csearch_path={schema}",
    }


def load_tool() -> object:
    spec = importlib.util.spec_from_file_location(
        "migrate_sqlite_to_pg_probe", WT / "scripts" / "migrate_sqlite_to_pg.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


import psycopg  # noqa: E402

admin = dict(kwargs("public"))
admin.pop("options")
with psycopg.connect(**admin) as conn:
    with conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        cur.execute(f'CREATE SCHEMA "{SCHEMA}"')
    conn.commit()

with psycopg.connect(**kwargs(SCHEMA)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            'CREATE TABLE "_migrate_run" ('
            " table_name text PRIMARY KEY, rows bigint NOT NULL,"
            " sha256 text NOT NULL,"
            " done_at timestamptz NOT NULL DEFAULT now())"
        )
        cur.execute(
            'INSERT INTO "_migrate_run" (table_name, rows, sha256) VALUES (%s,%s,%s)',
            ("fa_users", 7, "a" * 64),
        )
    conn.commit()

tool = load_tool()
target_url = RAW + ("&" if "?" in RAW else "?") + "options=" + urllib.parse.quote(
    f"-csearch_path={SCHEMA}", safe=""
)
target = tool.PgTarget(target_url)  # type: ignore[attr-defined]
try:
    meta = target.metadata_tables()
    print("RESULT metadata_tables ok:", meta)
except Exception as exc:  # noqa: BLE001 - 探针就是要抓真实异常类型
    print(f"RESULT raw_exception type={type(exc).__name__} msg={str(exc).splitlines()[0][:200]}")
try:
    target.record_meta("fa_users", 7, "b" * 64, "0014")
    print("RESULT record_meta ok")
except Exception as exc:  # noqa: BLE001
    print(f"RESULT record_meta raw_exception type={type(exc).__name__} msg={str(exc).splitlines()[0][:200]}")
target.close()

with psycopg.connect(**kwargs(SCHEMA)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = '_migrate_run' ORDER BY 1",
            (SCHEMA,),
        )
        print("RESULT columns:", [row[0] for row in cur.fetchall()])
with psycopg.connect(**admin) as conn:
    with conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
    conn.commit()
