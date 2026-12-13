#!/usr/bin/env python3
"""Read-only D1 credential scan with corrected colon-userinfo classification.

Scans added lines since 72958b9, full changed files, untracked evidence, the
archived engineering-log entry, and the new root engineering-log section.
Secret values are loaded from secret/*.env and never printed.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = Path(__file__).resolve().parent
PROJECT = ROOT.parents[3]
SECRET_DIR = Path(os.environ.get("FA_SECRET_DIR", PROJECT / "secret"))
BASE = os.environ.get("FA_SCAN_BASE", "72958b9")
LOG_MARKER = "## [2026-12-13] v1.4.1 构建加速 D1"

PATTERNS = {
    "private_key": re.compile(r"-----BEGIN " + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    "gitlab_token": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "bearer": re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}"),
    "url_userinfo": re.compile(r"https?://[^\s/:@]+:[^\s/@]+@"),
    # D1 note: unlike the historical R1 classifier, this includes ':' in userinfo.
    "pg_dsn_password": re.compile(r"postgres(?:ql)?(?:\+psycopg)?://[^\s/@]+@"),
    "presigned": re.compile("X-Amz-" + "Signature="),
}
HARD = {"private_key", "aws_access_key", "github_token", "gitlab_token", "slack_token", "bearer"}
SOFT = {"url_userinfo", "pg_dsn_password", "presigned"}
PLACEHOLDER = re.compile(r"://[^:/\s]+:(<|\$\{|\*\*\*|xxx|masked)", re.IGNORECASE)


def secret_values() -> list[str]:
    values: list[str] = []
    if not SECRET_DIR.is_dir():
        return values
    for path in sorted(SECRET_DIR.glob("*.env")):
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if not any(marker in key.upper() for marker in ("PASSWORD", "TOKEN", "SECRET", "API_KEY", "PRIVATE_KEY")):
                continue
            value = value.strip().strip("\"'")
            if len(value) >= 8 and "${" not in value and not value.startswith("/"):
                values.append(value)
    return values


def scan(chunks: list[str], label: str, values: list[str]) -> tuple[int, int]:
    hard = 0
    soft = 0
    for name, pattern in PATTERNS.items():
        for chunk in chunks:
            if not pattern.search(chunk):
                continue
            if name in SOFT:
                if name == "presigned" or PLACEHOLDER.search(chunk):
                    soft += 1
                else:
                    hard += 1
            else:
                hard += 1
    value_hits = sum(1 for value in values for chunk in chunks if value in chunk)
    hard += value_hits
    print(f"{label}: lines={len(chunks)} hard={hard} soft(placeholder/expired)={soft} value_hits={value_hits}")
    return hard, soft


def main() -> int:
    diff = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--unified=0", BASE, "--", "."],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    added = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    changed = subprocess.run(
        ["git", "diff", "--name-only", BASE, "--", "."],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8").split("\0")
    untracked = [name for name in untracked if name]

    full: list[str] = []
    for name in changed:
        path = ROOT / name
        if path.is_file():
            full.extend(path.read_text(encoding="utf-8", errors="replace").splitlines())
    evidence: list[str] = []
    for name in untracked:
        path = ROOT / name
        if path.is_file():
            evidence.extend(path.read_text(encoding="utf-8", errors="replace").splitlines())
    log_entry = EVIDENCE / "engineering_log_entry.md"
    log_lines = log_entry.read_text(encoding="utf-8").splitlines() if log_entry.is_file() else []
    root_log = PROJECT / "docs/project_engineering_log.md"
    root_log_lines: list[str] = []
    if root_log.is_file():
        text = root_log.read_text(encoding="utf-8")
        index = text.rfind(LOG_MARKER)
        if index >= 0:
            root_log_lines = text[index:].splitlines()

    values = secret_values()
    print(f"base={BASE} changed_files={len(changed)} added_lines={len(added)} untracked_files={len(untracked)}")
    print(f"secret_values_loaded={len(values)} (values not printed)")
    total_hard = 0
    total_soft = 0
    for label, chunks in (
        ("added-lines", added),
        ("changed-files-full", full),
        ("untracked-evidence", evidence),
        ("engineering-log-entry", log_lines),
        ("root-engineering-log-d1", root_log_lines),
    ):
        hard, soft = scan(chunks, label, values)
        total_hard += hard
        total_soft += soft
    print(f"TOTAL: hard={total_hard} soft(placeholder/expired)={total_soft}")
    print("RESULT: " + ("PASS (0 hard hits)" if total_hard == 0 else f"FAIL ({total_hard} hard hits)"))
    return 0 if total_hard == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
