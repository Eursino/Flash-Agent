"""Run the repo's pytest against the real PG matrix without putting credentials on the CLI.

Usage: python run_pg_tests.py <pytest args...>
"""
from __future__ import annotations

import os
import subprocess
import sys

WORKTREE = os.environ.get(
    "FA_TEST_WORKTREE", "/opt/data/projects/flash-agent/.worktrees/t_681a56bd"
)
PG_ENV = "/opt/data/projects/flash-agent/secret/pg.env"


def main() -> int:
    values: dict[str, str] = {}
    with open(PG_ENV, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip()
    url = (
        "postgresql+psycopg://{user}:{password}@{host}:{port}/{db}"
        "?sslmode={sslmode}"
    ).format(
        user=values["PG_OWNER_USER"],
        password=values["PG_OWNER_PASSWORD"],
        host=values["PG_HOST"],
        port=values["PG_PORT"],
        db=values["PG_DATABASE"],
        sslmode=values.get("PG_SSLMODE", "disable"),
    )
    env = dict(os.environ)
    env["FA_TEST_DB_DIALECT"] = "postgres"
    env["FA_TEST_PG_URL"] = url
    cmd = [sys.executable, "-m", "pytest", *sys.argv[1:]]
    return subprocess.call(cmd, cwd=WORKTREE, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
