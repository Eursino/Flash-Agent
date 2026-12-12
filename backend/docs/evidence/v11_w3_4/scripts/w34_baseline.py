"""W3-4：PG 基线 = Alembic head（含 0014_backup_metadata）实跑与 0014 往返。

步骤：
1. DROP+CREATE 空库 `flashagent_mig_check`，`alembic upgrade head`；
2. 断言 36 张 fa_ 表、`alembic_version=0014_backup_metadata`、heads 唯一；
3. 断言 `fa_backups` 三列（db_dialect/backup_format/server_version）存在且可空 TEXT；
4. **0014 单步往返**：`downgrade 0013_config_skill_ack` → 三列消失 → `upgrade head`
   → 三列回来、表数不变（证明 0014 在 PG 上可降级）。
输出 `baseline_head.json`；日志只含库名与 alembic 版本行，不含凭据。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg

from pg_common import MIG_DB, conn_kwargs, load_env, password_hits, run_alembic, write_json

BROKER_COLUMNS = {"db_dialect", "backup_format", "server_version"}

env = load_env()
result: dict = {"database": MIG_DB, "steps": []}


def record(name: str, ok: bool, detail=None, **payload) -> None:
    result["steps"].append({"step": name, "ok": bool(ok), "detail": detail, **payload})
    print(f"[{'OK' if ok else 'FAIL'}] {name} {detail}".rstrip())


def query(dbname: str, sql: str) -> list[tuple]:
    with psycopg.connect(**conn_kwargs(env, dbname)) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()


# 1. 重建空库
with psycopg.connect(**conn_kwargs(env, "postgres")) as admin:
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{MIG_DB}" WITH (FORCE)')
        cur.execute(f'CREATE DATABASE "{MIG_DB}"')
record("create_empty_db", True, f"database={MIG_DB}")

# 2. heads 唯一 + upgrade head
heads = run_alembic(env, MIG_DB, "heads")
head_lines = [line for line in heads["stdout"].splitlines() if line.strip()]
result["alembic_heads"] = head_lines
record("alembic_heads_single", heads["returncode"] == 0 and len(head_lines) == 1, head_lines)

upgrade = run_alembic(env, MIG_DB, "upgrade", "head")
result["upgrade_head"] = upgrade
record("upgrade_head", upgrade["returncode"] == 0, "空库 → head")

tables = [
    row[0]
    for row in query(
        MIG_DB,
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema='public' AND table_name LIKE 'fa\\_%' ORDER BY 1",
    )
]
version = query(MIG_DB, "SELECT version_num FROM alembic_version")[0][0]
result["fa_tables"] = len(tables)
result["schema_version"] = version
record("fa_tables_36", len(tables) == 36, len(tables))
record("version_is_0014", version == "0014_backup_metadata", version)

columns = {
    row[0]: {"data_type": row[1], "nullable": row[2]}
    for row in query(
        MIG_DB,
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='fa_backups'",
    )
}
result["fa_backups_columns"] = columns
record(
    "backup_metadata_columns_present",
    BROKER_COLUMNS <= set(columns)
    and all(columns[name]["data_type"] == "text" and columns[name]["nullable"] == "YES"
            for name in BROKER_COLUMNS),
    {name: columns.get(name) for name in sorted(BROKER_COLUMNS)},
)

# 4. 0014 单步往返（PG 可降级）
down = run_alembic(env, MIG_DB, "downgrade", "0013_config_skill_ack")
after_down = {
    row[0]
    for row in query(
        MIG_DB,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='fa_backups'",
    )
}
result["downgrade_0014"] = down
record(
    "downgrade_0014_drops_columns",
    down["returncode"] == 0 and not (BROKER_COLUMNS & after_down),
    sorted(BROKER_COLUMNS & after_down) or "columns dropped",
)

up2 = run_alembic(env, MIG_DB, "upgrade", "head")
after_up = {
    row[0]
    for row in query(
        MIG_DB,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='fa_backups'",
    )
}
tables_again = query(
    MIG_DB,
    "SELECT count(*) FROM information_schema.tables "
    "WHERE table_schema='public' AND table_name LIKE 'fa\\_%'",
)[0][0]
result["upgrade_again"] = up2
result["fa_tables_after_roundtrip"] = tables_again
record(
    "upgrade_0014_restores_columns",
    up2["returncode"] == 0 and BROKER_COLUMNS <= after_up and tables_again == 36,
    f"tables={tables_again}",
)

log_text = "".join(
    step.get("stdout", "") + step.get("stderr", "")
    for step in (heads, upgrade, down, up2)
)
hits = password_hits(log_text, env)
result["password_hits_in_logs"] = hits
record("credentials_not_leaked", not hits, hits or "no hits")

write_json("baseline_head.json", result)
failed = [step for step in result["steps"] if not step["ok"]]
print(f"SUMMARY steps={len(result['steps'])} failed={len(failed)}")
sys.exit(1 if failed else 0)
