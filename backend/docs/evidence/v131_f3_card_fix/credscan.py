"""凭据扫描（只输出计数/指纹，绝不打印明文值）。

取值面：``/opt/data/projects/flash-agent/secret/*.env``。
分类：
- **credential**（PASSWORD / SECRET / KEY / PASS / TOKEN）：命中即违规，必须 0；
- **identifier**（USER / HOST / DATABASE / CORP_ID / BOT_ID / URL / SSL）：非凭据，
  单独计数（命中只说明测试里复用了同名测试账号/主机标识，需人工判断是否本卡引入）。

扫描面：本卡改动面 + 证据/部署文档。
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

SECRET_DIR = Path("/opt/data/projects/flash-agent/secret")
ROOT = Path.cwd()

CREDENTIAL = re.compile(r"(PASSWORD|SECRET|TOKEN|KEY|PASS)$")
IDENTIFIER = re.compile(r"(USER|HOST|DATABASE|CORP_ID|BOT_ID|URL|SSLMODE|PORT)$")
SKIP_VALUE = re.compile(r"^[/~.]|[\\/]{1}.*[\\/]{1}|^(true|false|yes|no|\d+)$")


def collect_values() -> tuple[list[str], list[str]]:
    credentials: list[str] = []
    identifiers: list[str] = []
    for path in sorted(SECRET_DIR.glob("*.env")):
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().upper()
            value = value.strip().strip('"').strip("'")
            if len(value) < 8 or SKIP_VALUE.search(value):
                continue
            if CREDENTIAL.search(key):
                credentials.append(value)
            elif IDENTIFIER.search(key):
                identifiers.append(value)
    return credentials, identifiers


def scan_files() -> list[Path]:
    targets: list[Path] = []
    for rel in [
        "runtime/channels/wecom.py",
        "runtime/channels/manager.py",
        "shared/protocols/channel_schema.py",
        "mocks/mock_wecom.py",
        "docs/contracts/openapi.json",
        "docs/deployment/05_runtime.md",
        "docs/deployment/07_config_secrets.md",
        "docs/fix_log_backend_v131_f3_card_20261130.md",
        "docs/feat_log_backend_v131_f3_card_20261130.md",
        "docs/fix_log_backend_v131_f3_card_fix_20261130.md",
        "tests/test_v131_f3_card.py",
        "tests/test_v131_f3_card_fix.py",
        "tests/test_wecom_runtime_wiring.py",
    ]:
        path = ROOT / rel
        if path.is_file():
            targets.append(path)
    targets.extend(sorted(ROOT.glob("docs/evidence/v131_f3_card_fix/*")))
    return [path for path in targets if path.is_file()]


def main() -> int:
    credentials, identifiers = collect_values()
    files = scan_files()
    cred_hits: list[tuple[str, str]] = []
    ident_hits: list[tuple[str, str]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = str(path.relative_to(ROOT))
        for value in credentials:
            if value in text:
                cred_hits.append((rel, hashlib.sha256(value.encode()).hexdigest()[:8]))
        for value in identifiers:
            if value in text:
                ident_hits.append((rel, hashlib.sha256(value.encode()).hexdigest()[:8]))
    print(f"files_scanned={len(files)} credential_values={len(credentials)} "
          f"credential_hits={len(cred_hits)}")
    print(f"identifier_values={len(identifiers)} identifier_hits={len(ident_hits)}")
    for path, fingerprint in cred_hits:
        print(f"CREDENTIAL_HIT file={path} value_sha256_8={fingerprint}")
    for path, fingerprint in ident_hits:
        print(f"identifier_hit file={path} value_sha256_8={fingerprint} (非凭据：测试账号/主机标识)")
    return 1 if cred_hits else 0


if __name__ == "__main__":
    sys.exit(main())
