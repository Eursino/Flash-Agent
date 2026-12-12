"""凭据真实值扫描（本卡）：拿 secret/*.env 的口令真值扫本卡证据目录与改动面。

口径（承 v1.2.1 / v1.3 证据包）：只把「像凭据的键」当真值（键名含
PASS / SECRET / TOKEN / KEY / CREDENTIAL，且值 ≥8 字符）；命中只打印 ``文件:行号``，
不回显值；最后打印 ``real_value_hits=N`` 与 ``secret_values=M``（M 必须 > 0，否则扫描无效）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent")
WORKTREE = Path("/opt/data/projects/flash-agent/.worktrees/t_98523c5e")
SECRET_DIRS = [ROOT / "secret", Path("/opt/data/projects/flash-agent/secret")]

SENSITIVE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL)", re.IGNORECASE)

TARGETS = [
    WORKTREE / "runtime/channel_tools.py",
    WORKTREE / "runtime/service.py",
    WORKTREE / "tests/test_v131_http_channel_catalog.py",
    WORKTREE / "docs/contracts/openapi.json",
    WORKTREE / "docs/evidence/v131_http_channel_catalog",
    WORKTREE / "docs/fix_log_backend_v131_http_channel_catalog_20261130.md",
]


def needles() -> list[str]:
    values: set[str] = set()
    seen: set[Path] = set()
    for directory in SECRET_DIRS:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.env")):
            if path in seen:
                continue
            seen.add(path)
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip().strip('"').strip("'")
                if SENSITIVE.search(key) and len(value) >= 8:
                    values.add(value)
    return sorted(values, key=len, reverse=True)


def files(target: Path):
    if target.is_file():
        yield target
    elif target.is_dir():
        for path in sorted(target.rglob("*")):
            if path.is_file() and path.suffix in {".py", ".md", ".log", ".json", ".xml", ".txt", ".sh"}:
                yield path


def main() -> int:
    secrets = needles()
    hits = 0
    scanned = 0
    for target in TARGETS:
        for path in files(target):
            scanned += 1
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if any(secret in line for secret in secrets):
                    hits += 1
                    print(f"{path}:{number}")
    print(f"scanned_files={scanned} secret_values={len(secrets)} real_value_hits={hits}")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
