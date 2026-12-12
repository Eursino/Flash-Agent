"""凭据扫描：本卡产物（证据目录 + 改动文件）里是否出现 secret/pg.env 的真实口令值。

只输出命中计数与文件路径，**绝不回显口令**。
"""

from __future__ import annotations

import sys
from pathlib import Path

SECRET = Path("/opt/data/projects/flash-agent/secret/pg.env")
ROOTS = [
    Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/docs/evidence/v11_w4_1h"),
    Path("/opt/data/profiles/backend_dev/cache/scratch/w4_1h"),
]
FILES = [
    Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/scripts/migrate_sqlite_to_pg.py"),
    Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/scripts/migrate_sqlite_to_pg_drill.py"),
    Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/tests/test_migrate_sqlite_to_pg.py"),
    Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/docs/fix_log_backend_v11_w4_1h_20261125.md"),
]

KEYS = ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD")


def load_values() -> list[str]:
    values = []
    for line in SECRET.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() in KEYS and value.strip():
            values.append(value.strip())
    return values


def main() -> int:
    values = load_values()
    if len(values) != len(KEYS):
        print(f"[scan] 未能读到全部口令变量（{len(values)}/{len(KEYS)}）", file=sys.stderr)
        return 2
    targets: list[Path] = list(FILES)
    for root in ROOTS:
        if root.exists():
            targets.extend(path for path in root.rglob("*") if path.is_file())
    total_bytes = 0
    hits = 0
    for path in targets:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        total_bytes += len(data)
        for value in values:
            needle = value.encode()
            if needle in data:
                hits += 1
                print(f"[scan] HIT {path}")
    print(f"[scan] 文件={len(targets)} 字节={total_bytes} 真实口令命中={hits}")
    return 0 if hits == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
