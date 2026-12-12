"""凭据零泄漏自检：只对 pg.env 中 *_PASSWORD 三个值做全目录扫描。

输出只报命中的文件名（不打印值）；`password_hits=NONE` 表示零泄漏。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pg_common import EVIDENCE, REPO, load_env, write_json

env = load_env()
targets = ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD")
values = [env[key] for key in targets if env.get(key)]

roots = [
    EVIDENCE,
    REPO / "console" / "migrations",
    REPO / "console" / "db" / "backup.py",
    REPO / "console" / "db" / "dialect" / "postgres.py",
    REPO / "console" / "services" / "backup_service.py",
    REPO / "scripts" / "backup_restore_drill.py",
    REPO / "tests" / "test_migration_dialects.py",
    REPO / "tests" / "test_pg_backup.py",
    REPO / "tests" / "test_backup.py",
    REPO / "docs" / "project_engineering_log.md",
    Path("/opt/data/projects/flash-agent/docs/schema_postgres_v1.1.sql"),
]

scanned = 0
hits: list[str] = []
for root in roots:
    if not root.exists():
        continue
    files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
    for path in files:
        if path.suffix in {".pyc", ".pyo"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        if any(value and value in text for value in values):
            hits.append(str(path))

payload = {
    "scanned_files": scanned,
    "roots": [str(root) for root in roots if root.exists()],
    "password_hits": hits,
    "verdict": "NONE" if not hits else "LEAK",
}
write_json("leak_check.json", payload)
print(f"scanned_files={scanned} password_hits={'NONE' if not hits else hits}")
sys.exit(1 if hits else 0)
