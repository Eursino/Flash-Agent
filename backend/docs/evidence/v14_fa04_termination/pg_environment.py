#!/usr/bin/env python3
"""Record non-secret PostgreSQL matrix environment facts."""
from __future__ import annotations

import argparse
import json
import os
import platform
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="write report here; omit for read-only stdout")
    args = parser.parse_args()
    raw = os.environ.get("FA_TEST_PG_URL", "")
    if not raw:
        raise SystemExit("FA_TEST_PG_URL is required")
    url = make_url(raw)
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            version = connection.exec_driver_sql("SHOW server_version").scalar_one()
    finally:
        engine.dispose()
    report = {
        "python": platform.python_version(),
        "postgresql_server_version": version,
        "database": url.database,
        "dialect": "postgresql",
        "sslmode": url.query.get("sslmode"),
        "credential_values_recorded": False,
    }
    if args.output is not None:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
