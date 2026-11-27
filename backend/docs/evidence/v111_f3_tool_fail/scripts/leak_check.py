"""凭据零泄漏自检（t_164d4d47 证据包）。

做法：从项目 ``secret/*.env`` 读出**口令真值**，在「本卡改动的源码/用例 + 证据包」里
逐行搜索；命中只打印 ``文件:行号``（不回显真值），最后给出结论行。

用法（worktree 根目录）::

    <venv>/bin/python docs/evidence/v111_f3_tool_fail/scripts/leak_check.py

判定：``verdict=NONE`` 才算过；``secret_values=0`` 说明没读到 secret（假绿），必须修路径。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

TARGETS = [
    "runtime/channels/runner_result.py",
    "runtime/channels/wecom.py",
    "tests/test_v111_f3_tool_fail.py",
    "tests/test_local_exec_skill_workspace.py",
    "docs/fix_log_backend_v111_f3_tool_fail_20261127.md",
]

MIN_SECRET_LEN = 8
#: 只把「像凭据」的键当机密值：``PG_SSLMODE=disable`` / ``PG_DATABASE=flashagent`` 这类
#: 配置值会在源码里自然出现（"disabled"/logger 名），拿它们扫只会制造假阳性。
_SECRET_KEY_RE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL|PRIVATE)", re.IGNORECASE)
_VALUE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")


def project_root() -> Path:
    """向上找带 ``secret/`` 目录的祖先（worktree 在 ``.worktrees/x`` 也能找到）。"""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "secret").is_dir():
            return parent
    return Path("/opt/data/projects/flash-agent")


def secret_values(root: Path) -> list[str]:
    values: set[str] = set()
    for env_file in sorted((root / "secret").glob("*.env")):
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lstrip().startswith("#"):
                continue
            match = _VALUE_RE.match(line)
            if not match:
                continue
            if not _SECRET_KEY_RE.search(match.group(1)):
                continue
            value = match.group(2).strip().strip("'\"")
            if len(value) >= MIN_SECRET_LEN and value not in {"***", "changeme"}:
                values.add(value)
    return sorted(values)


def main() -> int:
    root = project_root()
    worktree = Path(__file__).resolve().parents[4]
    secrets = secret_values(root)
    files: list[Path] = []
    for rel in TARGETS:
        path = worktree / rel
        if path.is_file():
            files.append(path)
    files.extend(sorted((worktree / "docs/evidence/v111_f3_tool_fail").rglob("*.*"))
                 if (worktree / "docs/evidence/v111_f3_tool_fail").is_dir() else [])
    scanned = 0
    hits: list[str] = []
    for path in files:
        if not path.is_file() or path.name.endswith((".xml", ".png", ".jpg")):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += len(text.encode("utf-8"))
        for number, line in enumerate(text.splitlines(), start=1):
            for value in secrets:
                if value in line:
                    hits.append(f"{path.relative_to(worktree)}:{number}")
    print(
        f"scanned: {len(files)} files / {scanned} bytes; "
        f"secret_values: {len(secrets)}; hits: {len(hits)}"
    )
    for hit in hits:
        print(f"HIT {hit}")
    verdict = "NONE" if not hits else "LEAK"
    print(f"verdict={verdict}")
    return 0 if not hits else 1


if __name__ == "__main__":
    sys.exit(main())
