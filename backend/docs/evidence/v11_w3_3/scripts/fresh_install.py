"""PG fresh install：空库 alembic upgrade head → 结构探针 → downgrade base → 再 upgrade head。

输出 `fresh_install.json`；日志只含库名与 alembic 版本行，不含凭据。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg

from pg_common import (
    MIG_DB,
    conn_kwargs,
    load_env,
    password_hits,
    run_alembic,
    write_json,
)

env = load_env()
result: dict = {"database": MIG_DB, "steps": []}


def record(name: str, **payload) -> None:
    entry = {"step": name, "ts": round(time.time(), 3), **payload}
    result["steps"].append(entry)
    status = "OK" if payload.get("ok", True) else "FAIL"
    print(f"[{status}] {name} {payload.get('detail', '')}".rstrip())


# ---------------------------------------------------------------- 1. 重建空库
with psycopg.connect(**conn_kwargs(env, "postgres")) as admin:
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{MIG_DB}" WITH (FORCE)')
        cur.execute(f'CREATE DATABASE "{MIG_DB}"')
record("create_empty_db", ok=True, detail=f"database={MIG_DB}")

# ------------------------------------------------------- 2. 空库确认（0 张表）
with psycopg.connect(**conn_kwargs(env, MIG_DB)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name LIKE 'fa\\_%'"
        )
        fa_tables_before = cur.fetchone()[0]
record("fresh_db_is_empty", ok=fa_tables_before == 0, detail=f"fa_tables={fa_tables_before}")

# ------------------------------------------------------- 3. heads 必须唯一
heads_proc = run_alembic(env, MIG_DB, "heads")
head_lines = [line for line in heads_proc["stdout"].splitlines() if line.strip()]
result["alembic_heads"] = head_lines
result["alembic_heads_count"] = len(head_lines)
record(
    "alembic_heads_single",
    ok=heads_proc["returncode"] == 0 and len(head_lines) == 1,
    detail=f"heads={head_lines}",
)

# ------------------------------------------------------- 4. upgrade head（fresh）
t0 = time.monotonic()
up = run_alembic(env, MIG_DB, "upgrade", "head")
up_seconds = round(time.monotonic() - t0, 2)
result["upgrade"] = up
record(
    "upgrade_head_fresh",
    ok=up["returncode"] == 0,
    detail=f"{up_seconds}s",
)

# ------------------------------------------------------- 5. 结构事实（表数/版本）
with psycopg.connect(**conn_kwargs(env, MIG_DB)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name LIKE 'fa\\_%' ORDER BY 1"
        )
        tables = [row[0] for row in cur.fetchall()]
        cur.execute("SELECT version_num FROM alembic_version")
        version_rows = [row[0] for row in cur.fetchall()]
result["tables"] = tables
result["table_count"] = len(tables)
result["alembic_version"] = version_rows
record(
    "schema_present",
    ok=len(tables) == 36 and version_rows == ["0013_config_skill_ack"],
    detail=f"tables={len(tables)} version={version_rows}",
)

# 关键列类型（JSONB / IDENTITY / BYTEA / lower() 唯一索引 / 部分唯一索引）
checks: dict[str, bool] = {}
with psycopg.connect(**conn_kwargs(env, MIG_DB)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='fa_canary_releases'"
        )
        canary = dict(cur.fetchall())
        checks["canary_members_json_is_jsonb"] = canary.get("members_json") == "jsonb"
        checks["canary_batches_json_is_jsonb"] = canary.get("batches_json") == "jsonb"
        cur.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='fa_secrets'"
        )
        secrets = dict(cur.fetchall())
        checks["secrets_encrypted_value_is_bytea"] = (
            secrets.get("encrypted_value") == "bytea" and secrets.get("nonce") == "bytea"
        )
        cur.execute(
            "SELECT is_identity, identity_generation FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='fa_metric_samples' AND column_name='id'"
        )
        identity = cur.fetchone()
        checks["metric_id_is_identity"] = bool(identity) and identity[0] == "YES"
        cur.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='public' "
            "AND indexname='uq_users_username_lower'"
        )
        row = cur.fetchone()
        checks["username_lower_unique_index"] = bool(row) and "lower(" in row[0]
        cur.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='public' "
            "AND indexname='uq_canary_idempotency'"
        )
        row = cur.fetchone()
        checks["canary_partial_unique_index"] = bool(row) and "WHERE" in row[0]
        cur.execute(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal "
            "AND tgrelid='public.fa_audit_events'::regclass ORDER BY 1"
        )
        triggers = [r[0] for r in cur.fetchall()]
        checks["audit_append_only_triggers"] = triggers == [
            "trg_audit_no_delete",
            "trg_audit_no_update",
        ]
result["structural_checks"] = checks
record(
    "structural_checks",
    ok=all(checks.values()),
    detail=", ".join(f"{k}={v}" for k, v in checks.items()),
)

# ------------------------------------------------------- 6. downgrade base（往返）
t0 = time.monotonic()
down = run_alembic(env, MIG_DB, "downgrade", "base")
down_seconds = round(time.monotonic() - t0, 2)
result["downgrade"] = down
with psycopg.connect(**conn_kwargs(env, MIG_DB)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name LIKE 'fa\\_%'"
        )
        tables_after_down = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM alembic_version")
        version_rows_after_down = cur.fetchone()[0]
result["tables_after_downgrade"] = tables_after_down
result["version_rows_after_downgrade"] = version_rows_after_down
record(
    "downgrade_base_clean",
    ok=(
        down["returncode"] == 0
        and tables_after_down == 0
        and version_rows_after_down == 0
    ),
    detail=f"{down_seconds}s tables={tables_after_down} version_rows={version_rows_after_down}",
)

# ------------------------------------------------------- 7. 再 upgrade head（可重复）
t0 = time.monotonic()
up2 = run_alembic(env, MIG_DB, "upgrade", "head")
up2_seconds = round(time.monotonic() - t0, 2)
result["upgrade_again"] = up2
with psycopg.connect(**conn_kwargs(env, MIG_DB)) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name LIKE 'fa\\_%'"
        )
        tables_again = cur.fetchone()[0]
record(
    "upgrade_head_again",
    ok=up2["returncode"] == 0 and tables_again == 36,
    detail=f"{up2_seconds}s tables={tables_again}",
)

# ------------------------------------------------------- 8. 逐版本往返（0013→base→0013 已在步骤 6/7 覆盖；
#    再做一次 +1/-1 单步往返，验证增量迁移的 downgrade 可执行）
step_down = run_alembic(env, MIG_DB, "downgrade", "0012_skill_model")
step_up = run_alembic(env, MIG_DB, "upgrade", "head")
result["step_down"] = step_down
result["step_up"] = step_up
record(
    "single_step_roundtrip",
    ok=step_down["returncode"] == 0 and step_up["returncode"] == 0,
    detail="0013 → 0012 → 0013",
)

blob = "\n".join(
    step.get("stdout", "") + step.get("stderr", "") for step in result["steps"] if False
)
log_text = (up["stdout"] + up["stderr"] + down["stdout"] + down["stderr"])
result["password_hits_in_logs"] = password_hits(log_text, env)
record("credentials_not_leaked", ok=not result["password_hits_in_logs"])

write_json("fresh_install.json", result)
failed = [step for step in result["steps"] if step.get("ok") is False]
print(f"SUMMARY steps={len(result['steps'])} failed={len(failed)}")
sys.exit(1 if failed else 0)
