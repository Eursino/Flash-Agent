#!/usr/bin/env python3
"""Scan FA-05 R1 code, tests and evidence with real secret-env values."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROJECT = Path("/opt/data/projects/flash-agent")
EVIDENCE = ROOT / "docs/evidence/v14_fa05_fix_r1"
CHANGED = [
    ROOT / "runtime/service.py", ROOT / "runtime/task_result.py", ROOT / "runtime/case_runner.py",
    ROOT / "tests/test_fa05_runtime.py", ROOT / "tests/test_fa05_contract.py",
    ROOT / "tests/test_fa05_reconciliation.py",
    ROOT / "docs/evidence/v14_fa05_task_status/README.md",
    ROOT / "docs/evidence/v14_fa05_task_status/summary.json",
    ROOT / "docs/evidence/v14_fa05_task_status/openapi_md5.txt",
    PROJECT / "docs/project_engineering_log.md",
]


def main() -> int:
    needles = []
    for env in sorted((PROJECT / "secret").glob("*.env")):
        for raw in env.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip().strip("'\"")
            if len(value) < 8 or not re.search(r"PASSWORD|SECRET|TOKEN|_KEY", key.upper()):
                continue
            if value.startswith(("/", "~", ".")) or " " in value:
                continue
            needles.append((key.strip(), value))
    if not needles:
        raise SystemExit("No credential-shaped values found; scan refused")
    targets = set(CHANGED)
    targets.update(path for path in EVIDENCE.rglob("*") if path.is_file())
    matches = []
    for path in sorted(targets):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if any(value.encode() in data for _, value in needles):
            matches.append(str(path))
    report = {"files_scanned": len([path for path in targets if path.is_file()]),
              "secret_values_checked": len(needles), "match_count": len(matches),
              "matches": matches, "result": "PASS" if not matches else "FAIL"}
    (EVIDENCE / "secret_scan.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 1 if matches else 0


if __name__ == "__main__":
    raise SystemExit(main())
