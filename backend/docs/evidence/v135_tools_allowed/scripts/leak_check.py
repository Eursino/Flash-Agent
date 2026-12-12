"""凭据零泄漏自检（t_9208f9bd / FIX-TOOLS-ALLOWED-DEFAULT）。

从项目 ``secret/*.env`` 读出**口令真值**，在「本卡改动的源码/用例 + 证据包」里逐行搜索；
命中只打印 ``文件:行号``（不回显真值），最后给出结论行。

用法（worktree 仓库根目录）::

    <venv>/bin/python docs/evidence/v135_tools_allowed/scripts/leak_check.py

判定：``verdict=NONE`` 才算过；``secret_values=0`` 说明没读到 secret（假绿）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

TARGETS = [
    "shared/protocols/config_schema.py",
    "tests/test_v135_tools_allowed_default.py",
    "docs/evidence/v135_tools_allowed/README.md",
    "docs/evidence/v135_tools_allowed/semantics_before_33d0040.log",
    "docs/evidence/v135_tools_allowed/semantics_after_cbb5c22.log",
    "docs/evidence/v135_tools_allowed/postgres_matrix.log",
    "docs/evidence/v135_tools_allowed/stored_allowed_shapes.txt",
    "docs/evidence/v135_tools_allowed/null_allowed_probe.txt",
    "docs/evidence/v135_tools_allowed/scripts/probe_stored_allowed.py",
    "docs/evidence/v135_tools_allowed/scripts/probe_null_allowed.py",
]

MIN_SECRET_LEN = 8
_SECRET_KEY_RE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL|PRIVATE)", re.IGNORECASE)
_VALUE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")


def project_root() -> Path:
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
