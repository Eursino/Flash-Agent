"""把证据目录里的真实口令值替换成 ``***REDACTED***``（幂等），只输出替换计数。"""

from __future__ import annotations

import sys
from pathlib import Path

SECRET = Path("/opt/data/projects/flash-agent/secret/pg.env")
KEYS = ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD")
ROOTS = [
    Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/docs/evidence/v11_w4_1h"),
    Path("/opt/data/profiles/backend_dev/cache/scratch/w4_1h"),
]

values = [
    value.strip()
    for line in SECRET.read_text(encoding="utf-8").splitlines()
    for key, _, value in [line.partition("=")]
    if key.strip() in KEYS and value.strip()
]
if len(values) != len(KEYS):
    print("[redact] 未能读到全部口令变量", file=sys.stderr)
    raise SystemExit(2)

changed = 0
replaced = 0
for root in ROOTS:
    if not root.exists():
        continue
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix in {".db", ".xml"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        original = text
        for value in values:
            replaced += text.count(value)
            text = text.replace(value, "***REDACTED***")
        if text != original:
            path.write_text(text, encoding="utf-8")
            changed += 1
            print(f"[redact] {path}")
print(f"[redact] 文件={changed} 替换={replaced}")
