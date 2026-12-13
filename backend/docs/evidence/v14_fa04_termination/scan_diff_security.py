#!/usr/bin/env python3
"""Scan added FA-04 diff lines for common secret/injection anti-patterns."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PATTERNS = {
    "hardcoded_secret": re.compile(
        r"^\+.*(?:api_key|secret|password|token|passwd)\s*=\s*['\"][^'\"]{6,}['\"]", re.I
    ),
    "shell_injection": re.compile(r"^\+.*(?:os\.system\(|subprocess.*shell=True)"),
    "dangerous_eval_exec": re.compile(r"^\+.*(?:\beval\(|\bexec\()"),
    "unsafe_deserialization": re.compile(r"^\+.*pickle\.loads?\("),
    "sql_string_formatting": re.compile(r"^\+.*(?:execute\(f\"|\.format\(.*SELECT|\.format\(.*INSERT)"),
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="write report here; omit for read-only stdout")
    args = parser.parse_args()
    diff = (ROOT / "change.diff").read_text(encoding="utf-8")
    added = [line for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    matches = []
    for name, pattern in PATTERNS.items():
        for line in added:
            if pattern.search(line):
                matches.append({"pattern": name, "line_redacted": True})
    report = {
        "added_lines_scanned": len(added),
        "patterns": list(PATTERNS),
        "matches": matches,
        "match_count": len(matches),
        "result": "PASS" if not matches else "FAIL",
    }
    if args.output is not None:
        (args.output).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(report, ensure_ascii=False))
    return 1 if matches else 0


if __name__ == "__main__":
    raise SystemExit(main())
