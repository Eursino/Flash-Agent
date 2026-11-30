"""凭据真实值扫描（v1.3.1 INTEGRATE 卡 t_157414cf）。

口径（承 v1.2.1 / v1.3 证据包）：只把「像凭据的键」当真值（键名含
PASS / SECRET / TOKEN / KEY / CREDENTIAL，且值 ≥8 字符）；命中只打印 ``文件:行号``，
不回显值；最后打印 ``real_value_hits=N`` 与 ``secret_values=M``（M 必须 > 0）。

扫描面 = 本卡 worktree 的产品改动 + 契约 + 部署指南 + 证据目录 + 工程日志。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent")
WORKTREE = Path(
    "/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_157414cf"
)
SECRET_DIRS = [ROOT / "secret", Path("/opt/data/projects/flash-agent/secret")]

SENSITIVE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL)", re.IGNORECASE)

TARGETS = [
    WORKTREE / "console/services/secret_service.py",
    WORKTREE / "console/services/export_service.py",
    WORKTREE / "console/services/config_service.py",
    WORKTREE / "console/services/secret_injection.py",
    WORKTREE / "console/services/channel_audit_service.py",
    WORKTREE / "console/control/handlers.py",
    WORKTREE / "console/api/routes/runtime_self.py",
    WORKTREE / "console/api/schemas.py",
    WORKTREE / "runtime/channel_tools.py",
    WORKTREE / "runtime/channel_audit.py",
    WORKTREE / "runtime/channels/manager.py",
    WORKTREE / "runtime/channels/wecom.py",
    WORKTREE / "runtime/service.py",
    WORKTREE / "shared/protocols/channel_audit.py",
    WORKTREE / "shared/protocols/channel_schema.py",
    WORKTREE / "tests/test_v131_integrate_combo.py",
    WORKTREE / "tests/test_v131_integrate_minor.py",
    WORKTREE / "tests/test_v131_wecom_secret_ref.py",
    WORKTREE / "tests/test_v131_http_channel_catalog.py",
    WORKTREE / "tests/test_v131_channel_decision_audit.py",
    WORKTREE / "docs/contracts/openapi.json",
    WORKTREE / "docs/deployment/07_config_secrets.md",
    WORKTREE / "docs/evidence/v131_integrate",
    WORKTREE / "docs/fix_log_backend_v131_integrate_20261130.md",
]


def needles() -> list[str]:
    values: set[str] = set()
    seen: set[Path] = set()
    for directory in SECRET_DIRS:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.env")):
            if path in seen:
                continue
            seen.add(path)
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip().strip('"').strip("'")
                if SENSITIVE.search(key) and len(value) >= 8:
                    values.add(value)
    return sorted(values, key=len, reverse=True)


def files(target: Path):
    if target.is_file():
        yield target
    elif target.is_dir():
        for path in sorted(target.rglob("*")):
            if path.is_file() and path.suffix in {".py", ".md", ".log", ".json", ".xml", ".txt", ".sh"}:
                yield path


def main() -> int:
    values = needles()
    if not values:
        print("FATAL: 没有扫到任何凭据真值（secret/*.env 缺失），本次扫描无效")
        return 2
    hits = 0
    scanned = 0
    for target in TARGETS:
        for path in files(target):
            scanned += 1
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                for value in values:
                    if value in line:
                        hits += 1
                        print(f"HIT {path}:{line_no}")
                        break
    print(f"scanned_files={scanned} secret_values={len(values)} real_value_hits={hits}")
    return 0 if hits == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
