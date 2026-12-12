"""W4-6-fix2 m-1 / m-2 独立探针（修复前 vs 修复后对照）。

m-1：v1.0 源库被手工 stamp 到 code head（schema 仍 v1.0）→ ``--upgrade-source``
    修复前 exit 0 + ``[PASS]``（0 revision），修复后 exit 1 + schema_gaps。
m-2：v1.0 的 ``fa_nodes.capabilities_json`` 是对象形状（v1.1 CHECK 要求 array）→
    修复前 copy 阶段裸 psycopg ``CheckViolation``，修复后 preflight
    ``source_json_shape`` 拦截 + 列级清洗指引。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

PY = "/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python"
NOW = "2026-11-01T00:00:00Z"


def _pg_kwargs(url_text: str) -> dict:
    from sqlalchemy.engine import make_url

    url = make_url(url_text)
    kwargs = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": url.database,
    }
    for key in ("sslmode", "options"):
        if url.query.get(key):
            kwargs[key] = str(url.query[key])
    return kwargs


def _schema_url(schema: str) -> str:
    from sqlalchemy.engine import make_url

    url = make_url(os.environ["FA_TEST_PG_URL"])
    return url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )


def _admin(schema: str, sql: str) -> None:
    import psycopg

    base = {k: v for k, v in _pg_kwargs(os.environ["FA_TEST_PG_URL"]).items() if k != "options"}
    with psycopg.connect(**base, autocommit=True) as connection:
        with connection.cursor() as cur:
            cur.execute(sql.format(schema=schema))


def _run_tool(repo: Path, args: list[str]) -> dict:
    proc = subprocess.run(
        [PY, "scripts/migrate_sqlite_to_pg.py", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(repo)},
    )
    return {
        "exit": proc.returncode,
        "stdout_tail": [line for line in proc.stdout.strip().splitlines()[-6:] if line],
        "stderr_tail": [line for line in proc.stderr.strip().splitlines()[-2:] if line],
    }


def _report(path: Path) -> dict:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    checks = {item["check"]: item for item in (payload.get("preflight") or {}).get("checks", [])}
    shape = checks.get("source_json_shape") or {}
    return {
        "ok": payload.get("ok"),
        "error": payload.get("error"),
        "verify_passed": (payload.get("verify") or {}).get("passed"),
        "upgrade_schema_gaps": (payload.get("upgrade_source") or {}).get("schema_gaps"),
        "preflight_shape_passed": shape.get("passed"),
        "preflight_shape_detail": shape.get("detail"),
    }


def _seed(path: Path, baseline: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(baseline.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES ('u-1','admin','管理员','x','active',?,?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO fa_nodes (id, name, host_label, status, version, protocol_version,"
            " capabilities_json, created_at, updated_at)"
            " VALUES ('n-1','node-a','','online','1.0.0','1.0','[\"docker\"]',?,?)",
            (NOW, NOW),
        )
        connection.commit()
    finally:
        connection.close()


def _head_of(repo: Path) -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(repo / "alembic.ini"))
    config.set_main_option("script_location", str(repo / "console" / "migrations"))
    return str(ScriptDirectory.from_config(config).get_current_head())


def _checkpoint(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--schema", default="probe_m1m2_fix2")
    args = parser.parse_args()
    repo = Path(args.repo).resolve()
    baseline = repo / "docs" / "sqlite_legacy" / "v1_0_baseline.sql"
    head = _head_of(repo)
    work = Path(tempfile.mkdtemp(prefix="m1m2probe-"))
    out: dict = {"repo": str(repo), "code_head": head}
    out["git"] = subprocess.run(
        ["git", "log", "-1", "--format=%h %s"], cwd=str(repo), capture_output=True, text=True
    ).stdout.strip()

    # ---- m-1：stamp 到 head 但 schema 仍 v1.0 ----
    stale = work / "stamped_head_v1_0.db"
    _seed(stale, baseline)
    connection = sqlite3.connect(stale)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS alembic_version"
            " (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
        )
        connection.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (head,))
        connection.commit()
    finally:
        connection.close()
    out["m1_upgrade_source"] = _run_tool(
        repo,
        ["--source", f"sqlite:///{stale}", "--upgrade-source",
         "--upgrade-destination", str(work / "m1_copy.db"), "--report", str(work / "m1.json")],
    )
    out["m1_report"] = _report(work / "m1.json")

    # ---- m-2：JSON 形状违反 v1.1 CHECK ----
    _admin(args.schema, 'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    _admin(args.schema, 'CREATE SCHEMA "{schema}"')
    target = _schema_url(args.schema)
    v1_0 = work / "v1_0.db"
    _seed(v1_0, baseline)
    upgraded = work / "v1_0.upgraded.db"
    out["m2_upgrade"] = _run_tool(
        repo,
        ["--source", f"sqlite:///{v1_0}", "--upgrade-source",
         "--upgrade-destination", str(upgraded), "--report", str(work / "m2_up.json")],
    )
    connection = sqlite3.connect(upgraded)
    try:
        connection.execute(
            "UPDATE fa_nodes SET capabilities_json = ? WHERE id = 'n-1'", ('{"cpu": 4}',)
        )
        connection.commit()
    finally:
        connection.close()
    _checkpoint(upgraded)
    out["m2_migrate"] = _run_tool(
        repo,
        ["--source", f"sqlite:///{upgraded}", "--target", target, "--fresh",
         "--report", str(work / "m2.json")],
    )
    out["m2_report"] = _report(work / "m2.json")
    out["workdir"] = str(work)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
