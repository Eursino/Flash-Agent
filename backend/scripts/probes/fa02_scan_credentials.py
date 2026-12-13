#!/usr/bin/env python3
"""Read-only credential scan for FA-02 code, tests and evidence.

The scanner reads real PASSWORD values from ``pg.env`` but never prints them. A match
reports only the relative file path and variable name.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

DEFAULT_SCAN = (
    "runtime",
    "tests",
    "docs/evidence/v14_fa02_fix_r1",
    "docs/conversation_builder.md",
    "scripts/probes/fa02_equivalence_probe.py",
    "scripts/probes/fa02_compare_equivalence.py",
    "scripts/probes/fa02_scan_credentials.py",
)


def _secret_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key.endswith("PASSWORD") and len(value) >= 4:
            values[key] = value
    return values


def _files(root: Path, scan: list[str]) -> list[Path]:
    files: set[Path] = set()
    for relative in scan:
        path = root / relative
        if path.is_file():
            files.add(path)
        elif path.is_dir():
            files.update(item for item in path.rglob("*") if item.is_file())
    return sorted(files)


def scan(root: Path, secret_env: Path, scan_paths: list[str]) -> dict[str, object]:
    secrets = _secret_values(secret_env)
    if not secrets:
        raise SystemExit("No PASSWORD values found; scan refused")
    matches: list[dict[str, object]] = []
    files = _files(root, scan_paths)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for variable, value in secrets.items():
            if value in text:
                matches.append({
                    "file": str(path.relative_to(root)),
                    "variable": variable,
                    "variable_value_redacted": True,
                })
    return {
        "root": str(root),
        "scan_paths": scan_paths,
        "files_scanned": len(files),
        "secret_values_checked": len(secrets),
        "matches": matches,
        "match_count": len(matches),
        "result": "PASS" if not matches else "FAIL",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument(
        "--secret-env",
        type=Path,
        default=Path(os.environ.get("FA_SECRET_DIR", "/opt/data/projects/flash-agent/secret"))
        / "pg.env",
    )
    parser.add_argument("--scan", nargs="+", default=list(DEFAULT_SCAN))
    args = parser.parse_args()
    report = scan(args.root, args.secret_env, args.scan)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 1 if report["match_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
