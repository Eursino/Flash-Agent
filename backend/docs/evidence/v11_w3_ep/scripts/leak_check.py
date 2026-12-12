"""本卡证据零泄漏自检：用 secret/pg.env 的三个真实口令扫描本卡全部产物。

只打印命中的**文件名**（不打印命中片段/值），`verdict=NONE` 表示零泄漏。
用法：<venv>/bin/python docs/evidence/v11_w3_ep/scripts/leak_check.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
EVIDENCE = ROOT / "docs" / "evidence" / "v11_w3_ep"
SECRET = ROOT.parents[1] / "secret" / "pg.env"

TARGETS = ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD")

# 本卡改动过的所有文件（代码/测试/文档/证据），逐个字节扫
EXTRA = [
    ROOT / "console" / "db" / "fsguard.py",
    ROOT / "deploy" / "entrypoint-console.sh",
    ROOT / "scripts" / "migrate_and_bootstrap.py",
    ROOT / "tests" / "test_fsguard_cli_redaction.py",
    ROOT / "docs" / "deployment" / "02_console.md",
    ROOT / "docs" / "deployment" / "08_operations.md",
]


def load_secrets() -> list[str]:
    if not SECRET.is_file():
        return []
    values: list[str] = []
    for line in SECRET.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() in TARGETS and value.strip():
            values.append(value.strip())
    return values


def main() -> int:
    secrets = load_secrets()
    roots = [EVIDENCE, *EXTRA]
    scanned = 0
    hits: list[str] = []
    for root in roots:
        if not root.exists():
            continue
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
        for path in files:
            if path.suffix in {".pyc", ".pyo"}:
                continue
            scanned += 1
            raw = path.read_bytes()
            if any(secret.encode() in raw for secret in secrets):
                hits.append(str(path.relative_to(ROOT)))
    payload = {
        "secrets_loaded": len(secrets),
        "scanned_files": scanned,
        "hits": hits,
        "verdict": "NONE" if not hits else "LEAK",
    }
    (EVIDENCE / "leak_check.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
