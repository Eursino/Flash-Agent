"""把证据文件里出现的真实口令值就地替换为 ``***``（W4-3 证据脱敏）。

用法：python redact_evidence.py <dir> [<dir> ...]
口令只从 secret/pg.env 读入内存，不打印。
"""

from __future__ import annotations

import sys
from pathlib import Path

SECRET = Path("/opt/data/projects/flash-agent/secret/pg.env")
values = []
for line in SECRET.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, _, value = line.partition("=")
    value = value.strip().strip('"').strip("'")
    if key.endswith(("PASSWORD", "SECRET", "TOKEN")) and len(value) >= 8:
        values.append(value)

changed = []
for root in map(Path, sys.argv[1:]):
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        original = text
        for value in values:
            if value in text:
                text = text.replace(value, "***")
        if text != original:
            path.write_text(text, encoding="utf-8")
            changed.append(str(path))

print(f"redacted {len(changed)} file(s)")
for item in changed:
    print(" -", item)
