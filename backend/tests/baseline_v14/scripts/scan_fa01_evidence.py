#!/usr/bin/env python3
"""Scan FA-01 evidence with actual pg.env secret VALUES; never print a secret."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs/evidence/v14_fa01_baseline"
SECRET_ENV = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/opt/data/projects/flash-agent/secret/pg.env")


def scan_evidence(evidence: Path, secret_env: Path) -> dict:
    values = set()
    for raw in secret_env.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip("'\"")
        # Only PASSWORD values are credential material; DB/user/TLS settings are not secrets.
        if key.strip().endswith("PASSWORD") and len(value) >= 4:
            values.add(value)
    if not values:
        raise SystemExit("No non-trivial PASSWORD values found; scan refused")
    files = sorted(path for path in evidence.rglob("*") if path.is_file())
    matches = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for value in values:
            if value in text:
                matches.append({"file": path.name, "variable_value_redacted": True})
    return {"files_scanned": len(files), "secret_values_checked": len(values),
            "matches": matches, "match_count": len(matches),
            "result": "PASS" if not matches else "FAIL"}


def main() -> int:
    report = scan_evidence(EVIDENCE, SECRET_ENV)
    # Only the report is written; evidence files are never modified, even on a hit.
    (EVIDENCE / "secret_scan.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 1 if report["match_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
