"""凭据真实值扫描：拿 secret/*.env 里的口令真值扫改动面 + 证据目录。

判定口径（承 v1.2.1 证据包）：
- 只把「像凭据的键」当真值：键名含 PASS / SECRET / TOKEN / KEY / CREDENTIAL，值 ≥8 字符；
- ``PG_SSLMODE=disable`` / ``PG_DATABASE=flashagent`` 这类非凭据值不参与（自然出现）；
- 命中只打印 ``文件:行号``（不回显值），最后打印 ``real_value_hits=N``。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent")
WORKTREE = Path("/opt/data/projects/flash-agent/.worktrees/t_b89ab7c1")
SECRET_DIR = ROOT / "secret"

SENSITIVE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL)", re.IGNORECASE)

TARGETS = [
    WORKTREE / "console/api/routes/config_m2.py",
    WORKTREE / "console/api/routes/configs.py",
    WORKTREE / "console/api/schemas.py",
    WORKTREE / "console/db/models.py",
    WORKTREE / "console/services/canary_service.py",
    WORKTREE / "console/services/config_service.py",
    WORKTREE / "console/services/resource_service.py",
    WORKTREE / "console/migrations/versions/0018_canary_version_snapshot.py",
    WORKTREE / "shared/protocols/config_schema.py",
    WORKTREE / "shared/protocols/providers.py",
    WORKTREE / "scripts/sqlite_upgrade/manifest.json",
    WORKTREE / "scripts/sqlite_upgrade/ddl/0018_canary_version_snapshot.sql",
    WORKTREE / "tests/test_v13_retire_delete.py",
    WORKTREE / "tests/test_v112_config_publish.py",
    WORKTREE / "tests/test_v12_w2_1_operation_type_migration.py",
    WORKTREE / "docs/contracts/openapi.json",
    WORKTREE / "docs/evidence/v13_retire_delete",
    WORKTREE / "docs/fix_log_backend_v13_retire_delete_20261129.md",
    ROOT / "docs/contracts/openapi.json",
]


def needles() -> list[str]:
    values: set[str] = set()
    for path in sorted(SECRET_DIR.glob("*.env")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw = line.partition("=")
            if not SENSITIVE.search(key):
                continue
            value = raw.strip().strip('"').strip("'")
            if len(value) >= 8:
                values.add(value)
    return sorted(values)


def walk(path: Path):
    if path.is_file():
        yield path
        return
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            yield Path(dirpath) / name


def main() -> int:
    secrets = needles()
    print(f"secret_needles={len(secrets)}")
    files = 0
    hits = 0
    for target in TARGETS:
        if not target.exists():
            print(f"MISSING {target}")
            continue
        for path in walk(target):
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            files += 1
            for lineno, line in enumerate(text.splitlines(), start=1):
                for secret in secrets:
                    if secret in line:
                        hits += 1
                        print(f"HIT {path}:{lineno}")
                        break
    print(f"scanned_files={files}")
    print(f"real_value_hits={hits}")
    print("verdict=" + ("LEAK" if hits else "CLEAN"))
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
