"""R3 m-6 / m-7 探针：入口脚本与迁移脚本对「空串 / 非法 scheme / 方言路由」的行为。

做法：PATH 前置记录型 shim（``python`` / ``uvicorn``），不触碰任何真实数据库：

- ``python -m console.db.fsguard`` → **只记录**（不真跑）；
- ``python scripts/migrate_and_bootstrap.py`` → 只记录，exit 0；
- ``uvicorn`` → 只记录，exit 0。

迁移脚本侧（m-6）用``sys.executable`` 直接跑 ``scripts/migrate_and_bootstrap.py``：
URL 校验在**任何**库操作之前，非法输入不会连接数据库。

输出仅含退出码、是否出现 ``Traceback``、是否回显口令、首行文案（口令已替换占位符），
不含任何 DSN 原文。可对 baseline / fix 两个 worktree 各跑一次做 before/after 对账。

用法（仓库根）::

    <venv>/bin/python docs/evidence/v11_w3_7/scripts/probe_m6_m7.py \\
        --repo /path/to/worktree --out docs/evidence/v11_w3_7/m6_m7_before.json
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PASSWORD = "W37-Probe-Secret"

PY_SHIM = """#!/bin/sh
printf 'python %s\\n' "$*" >> "$PROBE_LOG"
exit 0
"""
UVICORN_SHIM = """#!/bin/sh
printf 'uvicorn %s\\n' "$*" >> "$PROBE_LOG"
exit 0
"""


def _write_shims(base: Path) -> Path:
    bin_dir = base / "shim-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (("python", PY_SHIM), ("uvicorn", UVICORN_SHIM)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def _sanitize(text: str) -> str:
    return text.replace(PASSWORD, "<PASSWORD>") if text else text


def _first_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return _sanitize(lines[0])[:160] if lines else ""


def _run_entrypoint(repo: Path, work: Path, label: str, database_url: str | None) -> dict[str, object]:
    case_dir = work / label
    case_dir.mkdir(parents=True, exist_ok=True)
    log = case_dir / "entrypoint.log"
    log.write_text("", encoding="utf-8")
    shim_bin = _write_shims(work)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "FA_DATABASE_URL", "FA_DB_FS_GUARD_ENABLED"}
    }
    env.update(
        {
            "PATH": f"{shim_bin}:{env.get('PATH', '/usr/bin:/bin')}",
            "PROBE_LOG": str(log),
            "PYTHONDONTWRITEBYTECODE": "1",
            "FA_BOOTSTRAP_ADMIN_USERNAME": "admin",
            "FA_BOOTSTRAP_ADMIN_PASSWORD": "",
        }
    )
    if database_url is not None:
        env["FA_DATABASE_URL"] = database_url
    proc = subprocess.run(
        ["sh", str(repo / "deploy/entrypoint-console.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    steps = [
        _sanitize(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    combined = _sanitize(proc.stdout + proc.stderr)
    return {
        "case": label,
        "exit_code": proc.returncode,
        "steps": steps,
        "fsguard_invoked": any("console.db.fsguard" in step for step in steps),
        "migrate_invoked": any("migrate_and_bootstrap.py" in step for step in steps),
        "uvicorn_invoked": any(step.startswith("uvicorn ") for step in steps),
        "traceback": "Traceback" in combined,
        "credential_echo": PASSWORD in combined,
        "stderr_first_line": _first_line(proc.stderr),
    }


def _run_migrate(repo: Path, label: str, database_url: str) -> dict[str, object]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "FA_DATABASE_URL", "FA_DB_FS_GUARD_ENABLED"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            str(repo / "scripts/migrate_and_bootstrap.py"),
            "--database-url",
            database_url,
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    combined = _sanitize(proc.stdout + proc.stderr)
    return {
        "case": label,
        "exit_code": proc.returncode,
        "traceback": "Traceback" in combined,
        "credential_echo": PASSWORD in combined,
        "stderr_first_line": _first_line(proc.stderr),
        "stderr_tail": _sanitize(
            "\n".join((proc.stderr or "").strip().splitlines()[-3:])
        )[:400],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    pg_dsn = f"postgresql+psycopg://fa_probe:{PASSWORD}@db.internal.invalid:5432/flash_agent"
    bad_dsn = f"mysql://fa_probe:{PASSWORD}@db.internal.invalid:3306/flash_agent"

    with tempfile.TemporaryDirectory(prefix="w37_probe_") as tmp:
        work = Path(tmp)
        entrypoint_cases = [
            _run_entrypoint(repo, work, "entrypoint_pg", pg_dsn),
            _run_entrypoint(repo, work, "entrypoint_sqlite", f"sqlite:///{work / 'console.db'}"),
            _run_entrypoint(repo, work, "entrypoint_empty", ""),
            _run_entrypoint(repo, work, "entrypoint_unset", None),
            _run_entrypoint(repo, work, "entrypoint_unsupported", bad_dsn),
        ]

    migrate_cases = [
        _run_migrate(repo, "migrate_empty", ""),
        _run_migrate(repo, "migrate_blank", "   "),
        _run_migrate(repo, "migrate_unsupported", bad_dsn),
        _run_migrate(repo, "migrate_unparsable", "not-a-url"),
    ]

    payload = {
        "repo": str(repo),
        "password_placeholder": "<PASSWORD>",
        "entrypoint_cases": entrypoint_cases,
        "migrate_cases": migrate_cases,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
