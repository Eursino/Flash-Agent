"""W4-3b 凭据零泄漏自检：用 secret/pg.env 的真实口令扫描本卡全部改动 + 证据产物。

只打印命中的**文件名**（不打印命中片段/值）；``verdict=NONE`` 表示零泄漏。
用法：<venv>/bin/python docs/evidence/v11_w4_3b/scripts/leak_scan.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parents[1]
ROOT = EVIDENCE.parents[2]
SECRET = Path("/opt/data/projects/flash-agent/secret/pg.env")
TARGETS = ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD")


def load_secrets() -> list[str]:
    if not SECRET.is_file():
        return []
    values: list[str] = []
    for line in SECRET.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() in TARGETS and value.strip():
            values.append(value.strip())
    return values


def changed_files(base: str) -> list[Path]:
    out = subprocess.run(
        ["git", "-C", str(ROOT), "diff", "--name-only", base],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [ROOT / name for name in out.splitlines() if name.strip()]


def all_evidence_files() -> list[Path]:
    return [path for path in EVIDENCE.rglob("*") if path.is_file()]


def main() -> int:
    secrets = load_secrets()
    if not secrets:
        print("verdict=NO_SECRET_FILE（无法读取 secret/pg.env，扫描不成立）")
        return 2
    targets = sorted({path for path in changed_files(sys.argv[1] if len(sys.argv) > 1 else "main")
                      if path.is_file()} | set(all_evidence_files()))
    hits: list[str] = []
    scanned_bytes = 0
    for path in targets:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        scanned_bytes += len(data)
        if any(value.encode() in data for value in secrets):
            hits.append(str(path.relative_to(ROOT)))
    print(f"files_scanned={len(targets)} bytes={scanned_bytes} secrets={len(secrets)}")
    for name in hits:
        print("HIT:", name)
    print("verdict=" + ("LEAK" if hits else "NONE"))
    return 0 if not hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
