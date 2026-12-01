"""v1.3.4 凭据扫描：secret/*.env 的真实值当针，扫本卡改动 + 未跟踪文件（真实值命中必须 0）。

适配自 docs/evidence/v132_deepseek_toolcall_r3/r3_credscan.py（基线 f8b7aa3）。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

WORKTREE = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_4556b152-be")
SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")
BASE = "f8b7aa3"

SENSITIVE_KEYS = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY|_KEY)$")
PATTERNS = [
    re.compile(r"postgresql(?:\+psycopg)?://[^\s:/@<>{}]+:[^\s@<>{}]+@"),
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
]


def secret_values() -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for env_file in sorted(SECRET_DIR.glob("*.env")):
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if not SENSITIVE_KEYS.search(key) or len(val) < 8:
                continue
            values.append((f"{env_file.name}:{key}", val))
    return values


def changed_files() -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", BASE, "--"],
        cwd=WORKTREE, capture_output=True, text=True, check=True,
    ).stdout
    files = [line for line in out.splitlines() if line.strip()]
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=WORKTREE, capture_output=True, text=True, check=True,
    ).stdout
    files += [line for line in untracked.splitlines() if line.strip()]
    return sorted(set(files))


def main() -> int:
    needles = secret_values()
    files = changed_files()
    real_hits: list[str] = []
    pattern_hits: list[str] = []
    scanned = 0
    for rel in files:
        path = WORKTREE / rel
        if not path.is_file() or "secret/" in rel:
            continue
        if path.suffix in {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".db", ".xml"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        for label, needle in needles:
            if needle in text:
                real_hits.append(f"{rel}: 含 {label} 的真实值")
        for pattern in PATTERNS:
            for match in pattern.finditer(text):
                pattern_hits.append(f"{rel}: {pattern.pattern!r} -> {match.group(0)[:24]}…")
    print(f"needles={len(needles)} files_scanned={scanned}")
    print(f"real_value_hits={len(real_hits)}")
    for hit in real_hits:
        print("REAL-HIT", hit)
    print(f"pattern_hits={len(pattern_hits)}")
    for hit in pattern_hits[:20]:
        print("PATTERN", hit)
    return 0 if not real_hits else 1


if __name__ == "__main__":
    sys.exit(main())
