#!/usr/bin/env python3
"""Read-only FA-05 evidence credential scan; never print secret values."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs/evidence/v14_fa05_task_status"
SECRET_ENV = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/opt/data/projects/flash-agent/secret/pg.env")


def main() -> int:
    values = set()
    for raw in SECRET_ENV.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip("'\"")
        if key.strip().endswith("PASSWORD") and len(value) >= 4:
            values.add(value)
    if not values:
        raise SystemExit("No PASSWORD values found; scan refused")
    files = sorted(path for path in EVIDENCE.rglob("*") if path.is_file())
    matches = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for value in values:
            if value in text:
                matches.append({"file": str(path.relative_to(EVIDENCE)), "redacted": True})
    report = {"files_scanned": len(files), "secret_values_checked": len(values),
              "match_count": len(matches), "matches": matches,
              "result": "PASS" if not matches else "FAIL"}
    (EVIDENCE / "secret_scan.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 1 if matches else 0


if __name__ == "__main__":
    raise SystemExit(main())
