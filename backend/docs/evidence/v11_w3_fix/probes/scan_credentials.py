"""凭据零泄漏扫描：三个 PG 口令字面量在产物/代码/日志里的命中数（必须为 0）。

扫描范围：被测树（工作树全树 + ``var/test-evidence`` JUnit/日志）+ 本卡证据目录
+ ``/opt/data/projects/flash-agent/docs``。``secret/`` 目录本身排除。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from _probe_common import EVIDENCE_DIR, TREE, load_pg_env, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
CASE = "security_scan"
MAX_BYTES = 20 * 1024 * 1024
EXCLUDED_DIR_NAMES = {".git", "secret", "node_modules", "__pycache__", ".venv"}
ROOTS = [
    TREE,
    EVIDENCE_DIR,
    Path("/opt/data/projects/flash-agent/docs"),
]


def _iter_files(root: Path):
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in EXCLUDED_DIR_NAMES]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                if path.stat().st_size > MAX_BYTES:
                    continue
            except OSError:
                continue
            yield path


def main() -> dict[str, Any]:
    env = load_pg_env()
    targets = {
        "PG_OWNER_PASSWORD": env["PG_OWNER_PASSWORD"],
        "PG_APP_PASSWORD": env["PG_APP_PASSWORD"],
        "PG_BACKUP_PASSWORD": env["PG_BACKUP_PASSWORD"],
    }
    hits: list[dict[str, str]] = []
    scanned = 0
    skipped_binary = 0
    for root in ROOTS:
        for path in _iter_files(root):
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:4096]:
                skipped_binary += 1
                continue
            scanned += 1
            text = data.decode("utf-8", errors="ignore")
            for key, value in targets.items():
                if value and value in text:
                    hits.append({"file": str(path), "key": key})
    return {
        "case": CASE,
        "label": LABEL,
        "roots": [str(root) for root in ROOTS],
        "files_scanned": scanned,
        "binary_skipped": skipped_binary,
        "hits": hits,
        "hit_count": len(hits),
        "clean": not hits,
    }


if __name__ == "__main__":
    payload = main()
    path = write_json(f"{CASE}_{LABEL}.json", payload)
    print(f"[probe] {CASE} {LABEL}: scanned={payload['files_scanned']} "
          f"hits={payload['hit_count']} -> {path}")
