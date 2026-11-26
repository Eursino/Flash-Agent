"""凭据扫描（W4-3c）：逐字节比对 secret/pg.env 里的真实口令 + DSN 形态，输出命中数。

不入库、不打印敏感值；只输出「文件 → 命中数」。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def main() -> int:
    targets = [Path(p) for p in sys.argv[1:]]
    env = load_env(SECRET_DIR / "pg.env")
    secrets = [
        ("PG_OWNER_PASSWORD", env.get("PG_OWNER_PASSWORD", "")),
        ("PG_APP_PASSWORD", env.get("PG_APP_PASSWORD", "")),
        ("PG_BACKUP_PASSWORD", env.get("PG_BACKUP_PASSWORD", "")),
    ]
    secrets = [(name, value) for name, value in secrets if len(value) >= 6]
    patterns = [f"postgresql+psycopg://", "invalid interpolation syntax"]
    total = 0
    for target in targets:
        if not target.exists() or target.is_dir():
            print(f"{target}: skip（缺失/目录）")
            continue
        data = target.read_bytes()
        hits = {name: data.count(value.encode()) for name, value in secrets}
        extra = {p: data.count(p.encode()) for p in patterns}
        total += sum(hits.values())
        print(f"{target}: bytes={len(data)} secret_hits={hits} patterns={extra}")
    print(f"TOTAL_SECRET_HITS={total}")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
