#!/usr/bin/env python3
"""Dependency-free static checks for the FA-04 changed Python surface."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BASE = "0e098e8"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="write report here; omit for read-only stdout")
    args = parser.parse_args()
    changed = subprocess.check_output(
        ["git", "diff", "--name-only", BASE, "--", "runtime", "tests"], cwd=ROOT, text=True
    ).splitlines()
    files = [ROOT / name for name in changed if name.endswith(".py")]
    files.extend(Path(__file__).resolve().parent.glob("*.py"))
    failures = []
    long_lines = []
    for path in sorted(set(files)):
        source = path.read_text(encoding="utf-8")
        try:
            compile(source, str(path), "exec")
        except SyntaxError as exc:
            failures.append({"file": str(path.relative_to(ROOT)), "error": str(exc)})
        for number, line in enumerate(source.splitlines(), 1):
            if len(line) > 110:
                long_lines.append({"file": str(path.relative_to(ROOT)), "line": number, "length": len(line)})
    report = {
        "files_checked": len(set(files)),
        "syntax_failures": failures,
        "lines_over_110": long_lines,
        "ruff_available": False,
        "result": "PASS" if not failures and not long_lines else "FAIL",
    }
    if args.output is not None:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
