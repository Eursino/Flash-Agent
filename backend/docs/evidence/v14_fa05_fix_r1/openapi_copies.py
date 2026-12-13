#!/usr/bin/env python3
"""Enumerate managed OpenAPI copies and every other same-hash disk copy."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROJECT = Path("/opt/data/projects/flash-agent")
MANAGED = [
    ROOT / "docs/contracts/openapi.json",
    PROJECT / "docs/contracts/openapi.json",
    PROJECT / "frontend/flash-agent-frontend/docs/contracts/openapi.json",
    PROJECT / "frontend/flash-agent-frontend/tests/contract-snapshot/openapi.json",
]
PRUNED = {".git", ".venv", "node_modules", "dist", "target", "__pycache__"}


def digest(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def main() -> int:
    rows = [{"path": str(path), "md5": digest(path), "managed": True} for path in MANAGED]
    expected = rows[0]["md5"]
    if any(row["md5"] != expected for row in rows):
        raise SystemExit("managed OpenAPI copies differ")
    managed_paths = {path.resolve() for path in MANAGED}
    others = []
    for directory, dirs, files in os.walk(PROJECT):
        dirs[:] = [name for name in dirs if name not in PRUNED]
        if "openapi.json" not in files:
            continue
        path = Path(directory) / "openapi.json"
        if path.resolve() in managed_paths:
            continue
        actual = digest(path)
        if actual == expected:
            others.append({"path": str(path), "md5": actual, "managed": False})
    report = {"md5": expected, "managed_count": len(rows), "managed_copies": rows,
              "other_same_hash_count": len(others), "other_same_hash_copies": sorted(
                  others, key=lambda row: row["path"])}
    (ROOT / "docs/evidence/v14_fa05_fix_r1/openapi_manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f"{row['md5']}  {row['path']}  managed={str(row['managed']).lower()}"
             for row in rows + sorted(others, key=lambda row: row["path"])]
    (ROOT / "docs/evidence/v14_fa05_fix_r1/openapi_md5.txt").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"md5": expected, "managed_count": len(rows),
                      "other_same_hash_count": len(others)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
