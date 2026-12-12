"""凭据零泄漏自检（t_92a4d069 / v1.2 W1-4 证据包）。

做法：从项目 ``secret/*.env`` 读出**口令真值**，在「本卡改动的源码/用例 + 证据包」里
逐行搜索；命中只打印 ``文件:行号``（不回显真值），最后给出结论行。

用法（仓库根目录，任意 worktree）::

    <venv>/bin/python docs/evidence/v12_w1_4/scripts/leak_check.py

判定：``verdict=NONE`` 才算过；``secret_values=0`` 说明没读到 secret（假绿），必须修路径。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

TARGETS = [
    "shared/protocols/tool_audit.py",
    "shared/protocols/envelope.py",
    "runtime/tool_audit.py",
    "runtime/http_tool.py",
    "runtime/control_client.py",
    "runtime/config_store.py",
    "runtime/service.py",
    "console/services/tool_audit_service.py",
    "console/services/audit_service.py",
    "console/control/handlers.py",
    "console/api/routes/ops.py",
    "console/api/schemas.py",
    "console/db/models.py",
    "console/migrations/versions/0015_audit_runtime_id.py",
    "tests/test_v12_w14_tool_audit.py",
    "docs/fix_log_backend_v12_w1_4_20261127.md",
    "docs/evidence/v12_w1_4/README.md",
]

MIN_SECRET_LEN = 8
#: 只把「像凭据」的键当机密值（``PG_SSLMODE=disable`` 这类配置值会自然出现在源码里）。
_SECRET_KEY_RE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL|PRIVATE)", re.IGNORECASE)
_VALUE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")


def project_root() -> Path:
    """向上找带 ``secret/`` 目录的祖先（worktree 在 ``.worktrees/x`` 也能找到）。"""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "secret").is_dir():
            return parent
    return Path("/opt/data/projects/flash-agent")


def secret_values(root: Path) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    secret_dir = root / "secret"
    if not secret_dir.is_dir():
        return values
    for path in sorted(secret_dir.glob("*.env")):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            if line.lstrip().startswith("#"):
                continue
            match = _VALUE_RE.match(line)
            if not match:
                continue
            key, value = match.group(1), match.group(2).strip().strip('"').strip("'")
            if not _SECRET_KEY_RE.search(key):
                continue
            if len(value) < MIN_SECRET_LEN:
                continue
            values.append((f"{path.name}:{key}", value))
    return values


def main() -> int:
    root = project_root()
    repo = Path(__file__).resolve().parents[4]
    if not (repo / "runtime").is_dir():
        repo = root / "backend" / "flash-agent-backend"
    values = secret_values(root)
    print(f"root={root}")
    print(f"repo={repo}")
    print(f"secret_values={len(values)}")
    hits = 0
    for name, value in values:
        for target in TARGETS:
            path = repo / target
            if not path.exists():
                print(f"missing_target={target}")
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(content.splitlines(), start=1):
                if value in line:
                    hits += 1
                    print(f"HIT {target}:{lineno} ({name})")
    print(f"hits={hits}")
    print(f"verdict={'NONE' if hits == 0 and values else 'LEAK' if hits else 'NO_SECRETS'}")
    return 0 if hits == 0 and values else 1


if __name__ == "__main__":
    sys.exit(main())
