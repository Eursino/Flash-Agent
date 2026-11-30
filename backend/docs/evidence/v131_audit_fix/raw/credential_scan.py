"""凭据真实值扫描（证据包与本次改动，期望 0 命中）。

口径：把 `secret/*.env` 里的**真实值**（长度 >= 8 的敏感值）当针，扫描
- 本分支相对基线 79e1dcb 的全部改动文本（代码 + 文档 + 证据）；
- 工作区里本次新增的未跟踪文件（证据包）；
另外用正则兜底扫常见凭据形态（带密码的连接串 / sk- / BotSecret 等）。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

WORKTREE = Path("/opt/data/projects/flash-agent/.worktrees/t_681a56bd")
SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")
BASE = "79e1dcb"

SENSITIVE_KEYS = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY|_KEY)$")
PATTERNS = [
    # 只认真实值：模板里的 <user>:<password> 占位不算凭据。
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
            if not SENSITIVE_KEYS.search(key):
                continue
            if len(val) < 8:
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
    hits: list[str] = []
    scanned = 0
    for rel in files:
        path = WORKTREE / rel
        if not path.is_file():
            continue
        if path.suffix in {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".db"}:
            continue
        if "secret/" in rel:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        for label, needle in needles:
            if needle in text:
                hits.append(f"{rel}: contains real value of {label}")
        for pattern in PATTERNS:
            for match in pattern.finditer(text):
                hits.append(f"{rel}: pattern {pattern.pattern!r} -> {match.group(0)[:32]}...")

    print(f"needles={len(needles)} files_scanned={scanned}")
    print(f"hits={len(hits)}")
    for hit in hits:
        print("HIT", hit)
    return 0 if not hits else 1


if __name__ == "__main__":
    sys.exit(main())
