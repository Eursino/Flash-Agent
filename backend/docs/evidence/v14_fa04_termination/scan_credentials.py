#!/usr/bin/env python3
"""Scan the FA-04 changed surface with real pg.env password values, never printing them."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = Path(__file__).resolve().parent
SECRET_ENV = Path("/opt/data/projects/flash-agent/secret/pg.env")
PROJECT_LOG = Path("/opt/data/projects/flash-agent/docs/project_engineering_log.md")
BASE = "0e098e8"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="write report here; omit for read-only stdout")
    args = parser.parse_args()
    values = set()
    for raw in SECRET_ENV.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip("'\"")
        if key.strip().endswith("PASSWORD") and len(value) >= 4:
            values.add(value.encode("utf-8"))
    if not values:
        raise SystemExit("No non-trivial PASSWORD values found; scan refused")

    changed = subprocess.check_output(
        ["git", "diff", "--name-only", BASE], cwd=ROOT, text=True
    ).splitlines()
    paths = {ROOT / name for name in changed if (ROOT / name).is_file()}
    paths.update(path for path in EVIDENCE.rglob("*") if path.is_file())
    if PROJECT_LOG.is_file():
        paths.add(PROJECT_LOG)

    matches = []
    for path in sorted(paths):
        data = path.read_bytes()
        if any(value in data for value in values):
            if path == PROJECT_LOG:
                label = "project_docs/project_engineering_log.md"
            else:
                label = str(path.relative_to(ROOT))
            matches.append({"file": label, "variable_value_redacted": True})
    report = {
        "files_scanned": len(paths),
        "secret_values_checked": len(values),
        "matches": matches,
        "match_count": len(matches),
        "result": "PASS" if not matches else "FAIL",
    }
    if args.output is not None:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 1 if matches else 0


if __name__ == "__main__":
    raise SystemExit(main())
