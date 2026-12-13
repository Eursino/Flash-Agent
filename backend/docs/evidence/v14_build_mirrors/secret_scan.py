#!/usr/bin/env python3
"""Read-only credential scan for the build-mirror change set.

Scans added diff lines and untracked evidence files. Secret values are loaded from
/opt/data/projects/flash-agent/secret/*.env when present and are never printed.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SECRET_DIR = Path(os.environ.get("FA_SECRET_DIR", "/opt/data/projects/flash-agent/secret"))
BASE_COMMIT = os.environ.get("FA_SCAN_BASE", "ffdd00f")

PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    "gitlab_token": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "url_userinfo": re.compile(r"https?://[^\s/:]+:[^\s/@]+@"),
}


def secret_values() -> list[str]:
    values: list[str] = []
    if not SECRET_DIR.is_dir():
        return values
    for path in sorted(SECRET_DIR.glob("*.env")):
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if not any(marker in key.upper() for marker in ("PASSWORD", "TOKEN", "SECRET", "API_KEY", "PRIVATE_KEY")):
                continue
            value = value.strip().strip("\"'")
            if len(value) >= 8 and "${" not in value:
                values.append(value)
    return values


def main() -> int:
    diff = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--unified=0", BASE_COMMIT, "--", "."],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout
    added_lines = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=ROOT, check=True, capture_output=True,
    ).stdout.decode("utf-8").split("\0")
    untracked_files = [Path(name) for name in untracked if name]
    scan_chunks = list(added_lines)
    for path in untracked_files:
        try:
            scan_chunks.extend((ROOT / path).read_text(encoding="utf-8").splitlines())
        except UnicodeDecodeError:
            scan_chunks.append((ROOT / path).read_bytes().decode("utf-8", errors="replace"))

    pattern_hits: list[str] = []
    for label, pattern in PATTERNS.items():
        for chunk in scan_chunks:
            if pattern.search(chunk):
                pattern_hits.append(label)
                break

    values = secret_values()
    value_hits = 0
    for value in values:
        if any(value in chunk for chunk in scan_chunks):
            value_hits += 1

    print(f"base_commit={BASE_COMMIT}")
    print(f"added_lines={len(added_lines)}")
    print(f"untracked_files={len(untracked_files)}")
    print(f"credential_values={len(values)}")
    print(f"pattern_hits={len(pattern_hits)}")
    print(f"value_hits={value_hits}")
    if pattern_hits:
        print(f"pattern_labels={','.join(sorted(set(pattern_hits)))}")
    print("RESULT: " + ("PASS" if not pattern_hits and value_hits == 0 else "FAIL"))
    return 0 if not pattern_hits and value_hits == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
