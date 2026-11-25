"""W4-6-fix2 M-1 独立探针：源库 WAL 未 checkpoint（提交 1 行不关连接）时的迁移行为。

复刻 R2 §6 M-1 的探针链，对**任意** repo 版本跑同一条时间线，从而给出「修复前 vs 修复后」
同一探针下的对照：

    1. v1.0 基线 SQLite 库（docs/sqlite_legacy/v1_0_baseline.sql）+ 1 行 admin；
    2. WAL 模式提交 1 行 ``u-wal`` 并**保持连接不关闭**（``-wal`` 非空）；
    3. 直接 migrate（--fresh）→ 记录 exit 与 PG 里 u-wal 行数；
    4. --upgrade-source → 记录 exit 与是否生成副本；
    5. 关闭连接 + TRUNCATE checkpoint → 重跑 --upgrade-source，再 migrate 副本 →
       记录 verify 结果与 PG 里 u-wal 行数。

只输出 JSON；DSN 只从 FA_TEST_PG_URL 读入，不回显（os.environ 直传子进程）。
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
    return url.update_query_dict(
        {"options": f"-csearch_path={schema}"}
    ).render_as_string(hide_password=False)


def _admin(schema: str, sql: str) -> None:
    import psycopg

    base = {k: v for k, v in _pg_kwargs(os.environ["FA_TEST_PG_URL"]).items() if k != "options"}
    with psycopg.connect(**base, autocommit=True) as connection:
        with connection.cursor() as cur:
            cur.execute(sql.format(schema=schema))


def _pg_counts(target_url: str) -> dict:
    import psycopg

    try:
        with psycopg.connect(**_pg_kwargs(target_url)) as connection:
            with connection.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM fa_users")
                total = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM fa_users WHERE username = 'u-wal'")
                wal_rows = int(cur.fetchone()[0])
    except psycopg.Error as exc:  # 目标库没建表时也算结论（旧版本可能什么都没写）
        return {"error": f"{type(exc).__name__}: {getattr(exc, 'sqlstate', '')}"}
    return {"pg_fa_users_total": total, "pg_u_wal_rows": wal_rows}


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
        "stdout_tail": [line for line in proc.stdout.strip().splitlines()[-8:] if line],
        "stderr_tail": [line for line in proc.stderr.strip().splitlines()[-2:] if line],
    }


def _report(path: Path) -> dict:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {
        "ok": payload.get("ok"),
        "error": payload.get("error"),
        "verify_passed": (payload.get("verify") or {}).get("passed"),
        "verify_required": len((payload.get("verify") or {}).get("required") or []),
        "schema_gaps": (payload.get("upgrade_source") or {}).get("schema_gaps"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--schema", default="probe_wal_fix2")
    args = parser.parse_args()
    repo = Path(args.repo).resolve()
    baseline = repo / "docs" / "sqlite_legacy" / "v1_0_baseline.sql"
    work = Path(tempfile.mkdtemp(prefix="walprobe-"))
    source = work / "flash_agent_console.db"

    connection = sqlite3.connect(source)
    try:
        connection.executescript(baseline.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES ('u-base','admin','管理员','x','active',?,?)",
            (NOW, NOW),
        )
        connection.commit()
    finally:
        connection.close()

    _admin(args.schema, 'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    _admin(args.schema, 'CREATE SCHEMA "{schema}"')
    target = _schema_url(args.schema)

    out: dict = {"repo": str(repo), "git": subprocess.run(
        ["git", "log", "-1", "--format=%h %s"], cwd=str(repo), capture_output=True, text=True
    ).stdout.strip()}

    live = sqlite3.connect(source)
    try:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES ('u-wal','u-wal','WAL 行','x','active',?,?)",
            (NOW, NOW),
        )
        live.commit()
        wal = Path(f"{source}-wal")
        out["wal_bytes_live"] = wal.stat().st_size if wal.exists() else 0
        # 源库的**真实**内容（WAL 感知连接，即 console 自己看到的行数）
        out["source_true_fa_users"] = int(
            live.execute("SELECT COUNT(*) FROM fa_users").fetchone()[0]
        )

        # A) 直接 migrate 源库：v1.0 未升 head（preflight 红），记下来说明它不是本探针的主路径
        out["A_migrate_v1_0_source"] = _run_tool(
            repo,
            ["--source", f"sqlite:///{source}", "--target", target, "--fresh",
             "--report", str(work / "r1.json")],
        )
        out["A_report"] = _report(work / "r1.json")

        # B) --upgrade-source（live WAL）：修复前 exit 0 且副本缺行；修复后 fail-closed
        out["B_upgrade_source_live_wal"] = _run_tool(
            repo,
            ["--source", f"sqlite:///{source}", "--upgrade-source",
             "--upgrade-destination", str(work / "copy.db"), "--report", str(work / "r2.json")],
        )
        out["B_report"] = _report(work / "r2.json")
        copy_path = work / "copy.db"
        out["B_copy_created"] = copy_path.exists()
        if copy_path.exists():
            probe = sqlite3.connect(copy_path)
            try:
                out["B_copy_fa_users"] = int(
                    probe.execute("SELECT COUNT(*) FROM fa_users").fetchone()[0]
                )
            finally:
                probe.close()
            # C) 迁移这份「live WAL 副本」：修复前 verify 7/7 全绿但 u-wal 丢行
            out["C_migrate_live_wal_copy"] = _run_tool(
                repo,
                ["--source", f"sqlite:///{copy_path}", "--target", target, "--fresh",
                 "--report", str(work / "r2b.json")],
            )
            out["C_report"] = _report(work / "r2b.json")
            out["C_pg"] = _pg_counts(target)
            copy_path.rename(work / "copy_from_live_wal.db")
    finally:
        live.close()

    checkpoint = sqlite3.connect(source)
    try:
        checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        checkpoint.commit()
    finally:
        checkpoint.close()
    wal = Path(f"{source}-wal")
    out["wal_bytes_after_checkpoint"] = wal.stat().st_size if wal.exists() else 0

    _admin(args.schema, 'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    _admin(args.schema, 'CREATE SCHEMA "{schema}"')
    out["D_upgrade_after_checkpoint"] = _run_tool(
        repo,
        ["--source", f"sqlite:///{source}", "--upgrade-source",
         "--upgrade-destination", str(copy_path), "--report", str(work / "r3.json")],
    )
    out["D_report"] = _report(work / "r3.json")
    out["E_migrate_copy"] = _run_tool(
        repo,
        ["--source", f"sqlite:///{copy_path}", "--target", target, "--fresh",
         "--report", str(work / "r4.json")],
    )
    out["E_migrate_report"] = _report(work / "r4.json")
    out["E_pg"] = _pg_counts(target)
    out["workdir"] = str(work)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
