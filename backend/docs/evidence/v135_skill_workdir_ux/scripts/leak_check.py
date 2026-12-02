"""凭据零泄漏自检：只扫描 `secret/*.env` 里的口令值是否出现在本卡改动/证据产物中。

只输出命中的**变量名**（不打印值本身）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT = Path("/opt/data/projects/flash-agent")
SECRET_DIR = PROJECT / "secret"
REPO = PROJECT / ".worktrees" / "t_19a756c9"
SECRET_KEYS = (
    "PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD",
)


def load_values() -> dict[str, set[str]]:
    values: dict[str, set[str]] = {}
    for path in SECRET_DIR.glob("*.env"):
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not value or len(value) < 6:
                continue
            if "PASSWORD" in key or "SECRET" in key or "KEY" in key or "TOKEN" in key:
                values.setdefault(value, set()).add(f"{path.name}:{key}")
    return values


def scan(paths: list[Path], values: dict[str, set[str]]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for value, names in values.items():
            if value in text:
                hits.extend((str(path), name) for name in sorted(names))
    return hits


def main() -> None:
    changed = subprocess.run(
        ["git", "diff", "--name-only", "04a6bd6"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    paths = [REPO / name for name in [*changed, *untracked]
             if not name.startswith("var/")]
    hits = scan(paths, load_values())
    if hits:
        print(f"FAIL: {len(hits)} credential hit(s)")
        for path, name in hits:
            print(f"  {path} <- {name}")
        sys.exit(1)
    print(f"OK: checked {len(paths)} files, 0 credential hits")


if __name__ == "__main__":
    main()
