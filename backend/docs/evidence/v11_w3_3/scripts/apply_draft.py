"""把权威 PG 草案 `docs/schema_postgres_v1.1.sql` 逐语句实跑到校验库 flashagent_schema_check。

语句切分为「注释 / 单引号字符串 / $$ 美元引用」感知，避免函数体内的分号被误切。
输出 `draft_apply.json`（逐条语句：起始行号、耗时、成功/失败与 SQLSTATE）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg

from pg_common import DRAFT_DB, PROJECT, conn_kwargs, load_env, password_hits, write_json

SCHEMA_SQL = PROJECT / "docs" / "schema_postgres_v1.1.sql"


def split_statements(sql: str) -> list[tuple[int, str]]:
    stmts: list[tuple[int, str]] = []
    buf: list[str] = []
    i, n, line, start_line = 0, len(sql), 1, 1
    in_string = False
    in_comment = False
    in_dollar = False
    started = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_comment:
            if ch == "\n":
                in_comment = False
                if started:
                    buf.append(ch)
                line += 1
            i += 1
            continue
        if in_string:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 2
                    continue
                in_string = False
            elif ch == "\n":
                line += 1
            i += 1
            continue
        if in_dollar:
            buf.append(ch)
            if ch == "$" and sql[i : i + 2] == "$$":
                buf.append("$")
                i += 2
                in_dollar = False
                continue
            if ch == "\n":
                line += 1
            i += 1
            continue
        if ch == "-" and nxt == "-":
            in_comment = True
            i += 2
            continue
        if ch == "'":
            in_string = True
            started = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$" and sql[i : i + 2] == "$$":
            in_dollar = True
            started = True
            buf.append("$$")
            i += 2
            continue
        if ch == ";":
            text = "".join(buf).strip()
            if text:
                stmts.append((start_line, text))
            buf, started = [], False
            i += 1
            continue
        if not started and not ch.isspace():
            started = True
            start_line = line
        if started:
            buf.append(ch)
        if ch == "\n":
            line += 1
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append((start_line, tail))
    return stmts


env = load_env()
sql_text = SCHEMA_SQL.read_text(encoding="utf-8")
statements = split_statements(sql_text)
keep_db = "--keep" in sys.argv[1:]
out_name = "draft_apply_rerun.json" if keep_db else "draft_apply.json"

if not keep_db:
    with psycopg.connect(**conn_kwargs(env, "postgres")) as admin:
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{DRAFT_DB}" WITH (FORCE)')
            cur.execute(f'CREATE DATABASE "{DRAFT_DB}"')

results: list[dict] = []
failures: list[dict] = []
with psycopg.connect(**conn_kwargs(env, DRAFT_DB)) as conn:
    conn.autocommit = True
    for line_no, statement in statements:
        t0 = time.monotonic()
        entry = {
            "line": line_no,
            "kind": statement.split()[0].upper() + " " + statement.split()[1].upper()
            if len(statement.split()) > 1
            else statement.split()[0].upper(),
            "statement_head": " ".join(statement.split())[:90],
        }
        try:
            with conn.cursor() as cur:
                cur.execute(statement)
            entry["ok"] = True
            entry["ms"] = round((time.monotonic() - t0) * 1000, 2)
        except Exception as exc:  # noqa: BLE001 - 逐条记录，继续跑出全量错误
            conn.rollback()
            entry["ok"] = False
            entry["sqlstate"] = getattr(exc, "sqlstate", None)
            entry["error"] = str(exc).splitlines()[0][:300]
            failures.append(entry)
        results.append(entry)

by_kind: dict[str, int] = {}
for entry in results:
    by_kind[entry["kind"]] = by_kind.get(entry["kind"], 0) + 1

payload = {
    "database": DRAFT_DB,
    "schema_file": str(SCHEMA_SQL),
    "statements": len(results),
    "ok": sum(1 for e in results if e["ok"]),
    "failed": len(failures),
    "by_kind": by_kind,
    "failures": failures,
    "results": results,
    "password_hits_in_sql": password_hits(sql_text, env),
}
write_json(out_name, payload)
print(
    f"statements={payload['statements']} ok={payload['ok']} failed={payload['failed']} "
    f"kinds={by_kind}"
)
for f in failures:
    print("FAIL line", f["line"], f.get("sqlstate"), f.get("error"))
sys.exit(1 if failures else 0)
