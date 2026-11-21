"""扫描历史 commit 的 OpenAPI paths 数量（核对项 77 vs 79 用）。

对每个候选 commit：git worktree add --detach → 用仓库 .venv 解释器 + PYTHONPATH=<worktree>
构建 app 取 app.openapi() 的 paths 数量 → 移除 worktree。产物只打印，供重定向落盘。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
VENV_PY = REPO / ".venv/bin/python"
COMMITS = [
    "aaadfae",
    "6b6073a",
    "03033e9",
    "6407977",
    "6908053",
    "f9a2116",
    "199a9b8",
    "42a23b8",
    "3f8e2f6",
    "d9c1ab0",
    "80ec0fb",
]

SPEC_SCRIPT = textwrap.dedent(
    """
    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="development",
        database_url="sqlite:///./var/scan.db",
        session_secret="openapi-export-secret-at-least-32-chars",
        allowed_origins="http://localhost:5173",
    )
    print(len(create_app(settings).openapi().get("paths", {})))
    """
)


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="def012-scan-", dir="/tmp"))
    inner = base / "_count_paths.py"
    inner.write_text(SPEC_SCRIPT, encoding="utf-8")
    rows: list[tuple[str, str, str, str]] = []
    try:
        for c in COMMITS:
            wt = base / c
            add = subprocess.run(
                ["git", "worktree", "add", "--detach", str(wt), c],
                cwd=REPO, capture_output=True, text=True,
            )
            if add.returncode != 0:
                rows.append((c, "worktree-failed", "", add.stderr.strip()[:200]))
                continue
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env["PYTHONPATH"] = str(wt)
            run = subprocess.run(
                [str(VENV_PY), str(inner)], cwd=wt, env=env,
                capture_output=True, text=True, timeout=180,
            )
            lines = run.stdout.strip().splitlines()
            count = lines[-1] if lines else "ERR"
            err = run.stderr.strip().splitlines()[-1][:160] if run.stderr.strip() else ""
            subj = subprocess.run(
                ["git", "log", "-1", "--format=%ad %s", "--date=format:%m-%d %H:%M", c],
                cwd=REPO, capture_output=True, text=True,
            ).stdout.strip()
            rows.append((c, count, subj, err))
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)],
                           cwd=REPO, capture_output=True, text=True)
    finally:
        subprocess.run(["git", "worktree", "prune"], cwd=REPO, capture_output=True, text=True)
        shutil.rmtree(base, ignore_errors=True)

    for c, count, subj, err in rows:
        print(f"{c}  paths={count:>4}  {subj}" + (f"  [stderr] {err}" if err else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
