"""P2-3（①）A/B 探针：FA_DATABASE_URL 抢占 alembic 目标。

建一个**空的**临时库充当「生产库」（FA_DATABASE_URL），然后分别用基线 drill 与修复后 drill
演练 —— 基线会把 alembic 迁移打到这个空库（演练源库 0 表 → `relation "fa_users" does not exist`），
修复后只打演练临时库、空库保持 0 表。

用法：
  python probe_hijack_ab.py <baseline_tree> <fixed_tree> <out_json>
环境变量：FA_TEST_PG_URL（owner 口令，只经 env，不落盘）、PATH 含 pg_dump/pg_restore shim。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

PG_URL = os.environ["FA_TEST_PG_URL"]
PYTHON = sys.executable
PROBE_DB = "fa_probe_hijack_target"


def admin_engine():
    return create_engine(PG_URL, isolation_level="AUTOCOMMIT")


def table_count(db_name: str) -> int:
    url = make_url(PG_URL).set(database=db_name)
    engine = create_engine(url.render_as_string(hide_password=False))
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("select count(*) from information_schema.tables "
                     "where table_schema='public' and table_name like 'fa_%'")
            ).scalar_one()
        return int(rows)
    finally:
        engine.dispose()


def ensure_probe_db() -> None:
    engine = admin_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{PROBE_DB}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{PROBE_DB}"'))
    finally:
        engine.dispose()


def drop_probe_db() -> None:
    engine = admin_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{PROBE_DB}" WITH (FORCE)'))
    finally:
        engine.dispose()


def run_drill(tree: Path, workdir: Path) -> dict:
    env = dict(os.environ)
    env["FA_DATABASE_URL"] = make_url(PG_URL).set(database=PROBE_DB).render_as_string(
        hide_password=False
    )
    env.pop("FA_PG_DUMP_BIN", None)
    env.pop("FA_PG_RESTORE_BIN", None)
    cmd = [
        PYTHON, str(tree / "scripts" / "backup_restore_drill.py"), "--dialect", "postgres",
        "--pg-url", PG_URL, "--workdir", str(workdir),
        "--report", str(workdir / "report.json"),
    ]
    started = time.time()
    proc = subprocess.run(cmd, cwd=str(tree), env=env, capture_output=True, text=True, timeout=600)
    tail = (proc.stdout + proc.stderr).strip().splitlines()
    return {
        "tree": str(tree),
        "rc": proc.returncode,
        "elapsed_s": round(time.time() - started, 1),
        "relation_missing": any("relation \"fa_users\" does not exist" in line for line in tail),
        "passes": sum(1 for line in tail if line.startswith("[PASS]")),
        "fails": sum(1 for line in tail if line.startswith("[FAIL]")),
        "fail_lines": [line for line in tail if line.startswith("[FAIL]")],
        "error_lines": [line for line in tail if "Error" in line or "Failed" in line
                        or "does not exist" in line][:6],
        "tail": tail[-6:],
    }


def redact(text: str) -> str:
    """证据里不落任何真口令。"""
    url = make_url(PG_URL)
    if url.password:
        text = text.replace(url.password, "***REDACTED***")
        from urllib.parse import quote

        text = text.replace(quote(url.password, safe=""), "***REDACTED***")
    return text


def main() -> int:
    baseline = Path(sys.argv[1])
    fixed = Path(sys.argv[2])
    out = Path(sys.argv[3])
    scratch = Path("/opt/data/profiles/backend_dev/cache/scratch/probe-hijack")
    results: dict[str, object] = {}
    ensure_probe_db()
    try:
        results["baseline"] = run_drill(baseline, scratch / "baseline")
        results["probe_db_tables_after_baseline"] = table_count(PROBE_DB)
        ensure_probe_db()
        results["fixed"] = run_drill(fixed, scratch / "fixed")
        results["probe_db_tables_after_fixed"] = table_count(PROBE_DB)
    finally:
        drop_probe_db()
    payload = redact(json.dumps(results, ensure_ascii=False, indent=2))
    out.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
