"""t_9208f9bd 存量配置核实（只读）：已落库配置里 tools.allowed 的形态分布。

只做 SELECT，不改任何数据；口令从 secret/pg.env 读，不落日志（只打印形态统计）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, "/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_9208f9bd")

import psycopg  # noqa: E402

ENV = Path("/opt/data/projects/flash-agent/secret/pg.env")


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value
    return values


def classify(body_raw: object) -> str:
    if not isinstance(body_raw, dict):
        body = json.loads(body_raw) if isinstance(body_raw, str) else {}
    else:
        body = body_raw
    tools = body.get("tools") if isinstance(body, dict) else None
    if not isinstance(tools, dict):
        return "no_tools_section"
    if "allowed" not in tools:
        return "allowed_missing(unrestricted)"
    allowed = tools.get("allowed")
    if allowed is None:
        return "allowed_null(unrestricted)"
    if isinstance(allowed, list) and not allowed:
        return "allowed_empty(ALL_BANNED)"
    if isinstance(allowed, list):
        return f"allowed_whitelist({len(allowed)})"
    return f"allowed_other({type(allowed).__name__})"


def main() -> int:
    env = load_env()
    dsn = (
        f"host={env['PG_HOST']} port={env['PG_PORT']} dbname={env['PG_DATABASE']} "
        f"user={env['PG_OWNER_USER']} password={env['PG_OWNER_PASSWORD']} sslmode=disable"
    )
    queries = {
        "templates": "SELECT name, scope_type, body_json FROM public.fa_config_templates",
        "versions": "SELECT template_id, version_no, body_json FROM public.fa_config_versions",
    }
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        for label, sql in queries.items():
            try:
                rows = conn.execute(sql).fetchall()
            except Exception as exc:  # noqa: BLE001
                print(f"{label}: ERROR {type(exc).__name__}")
                continue
            print(f"== {label}: {len(rows)} rows")
            tally: dict[str, int] = {}
            for row in rows:
                key = classify(row[-1])
                tally[key] = tally.get(key, 0) + 1
            for key in sorted(tally):
                print(f"   {key}: {tally[key]}")
            if label == "templates":
                for row in rows:
                    name, scope_type = row[0], row[1]
                    if scope_type == "global":
                        print(f"   global template: name={name!r} shape={classify(row[-1])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
