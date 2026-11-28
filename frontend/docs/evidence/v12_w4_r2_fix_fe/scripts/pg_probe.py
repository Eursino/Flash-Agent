"""P2-1 smoke：PG 连通性探针（不回显凭据）。"""
import os

import psycopg

url = (
    f"postgresql://{os.environ['PG_OWNER_USER']}:{os.environ['PG_OWNER_PASSWORD']}"
    f"@{os.environ['PG_HOST']}:{os.environ['PG_PORT']}/{os.environ['PG_DATABASE']}?sslmode=disable"
)
with psycopg.connect(url, connect_timeout=8) as conn:
    print("PG OK:", conn.execute("select version()").fetchone()[0][:40])
    print("current db:", os.environ["PG_DATABASE"])
    rows = conn.execute(
        "select datname from pg_database where datname like 'p21%' or datname like '%smoke%'"
    ).fetchall()
    print("existing smoke dbs:", rows)
