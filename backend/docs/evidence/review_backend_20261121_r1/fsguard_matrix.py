"""fsguard CLI 真实进程矩阵（复审独立复跑）：不同 URL 写法 → 探测目录/退出码。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
PY = str(ROOT / ".venv" / "bin" / "python")
NFS = "/opt/data/projects/flash-agent/backend/flash-agent-backend/var"
URLS = [
    ("nfs_absolute", f"sqlite:///{NFS}/rv2_nfs.db"),
    ("tmpfs_absolute", "sqlite:////dev/shm/rv2_fs.db"),
    ("file_uri_nfs", f"sqlite:///file:{NFS}/rv2_nfs.db?uri=true"),
    ("file_uri_tmpfs", "sqlite:///file:/dev/shm/rv2_fs.db?uri=true"),
    ("file_uri_three_slash", "sqlite:///file:///dev/shm/rv2_fs.db"),
    ("file_uri_bad_authority", "sqlite:///file://remote/rv2.db?uri=true"),
    ("relative", "sqlite:///./var/rv2_rel.db"),
    ("memory_plain", "sqlite://"),
    ("memory_colon", "sqlite:///:memory:"),
    ("memory_file_uri", "sqlite:///file::memory:?cache=shared&uri=true"),
    ("memory_mode", "sqlite:////dev/shm/rv2_fs.db?mode=memory&uri=true"),
    ("explicit_driver", "sqlite+pysqlite:////dev/shm/rv2_fs.db"),
    ("non_sqlite", "postgresql://localhost/rv2"),
    ("empty", ""),
    ("garbage", "sqlite:///%zz"),
]

out = {"cwd": str(ROOT), "cases": []}
for name, url in URLS:
    proc = subprocess.run(
        [PY, "-m", "console.db.fsguard", "--database-url", url],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
    )
    out["cases"].append({
        "name": name,
        "url": url,
        "exit": proc.returncode,
        "stdout": proc.stdout.strip().splitlines()[:2],
        "stderr": proc.stderr.strip().splitlines()[:2],
    })
Path("/opt/data/profiles/backend_reviewer/cache/scratch/rv2/fsguard_matrix.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
for case in out["cases"]:
    print(f"{case['name']:24s} exit={case['exit']} {case['stdout'] or case['stderr']}")
sys.exit(0)
