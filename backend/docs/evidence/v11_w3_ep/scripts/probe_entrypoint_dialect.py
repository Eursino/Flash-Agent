"""M-2 探针：`deploy/entrypoint-console.sh` 在 PG / SQLite 两种方言下的入口路由。

做法：把 `python` 与 `uvicorn` 换成**记录型 shim**（PATH 前置），
- `python -m console.db.fsguard` → 真跑（观察是否被调用 / 退出码）；
- `python scripts/migrate_and_bootstrap.py` → 只记录并 exit 0（不触碰真实库）；
- `uvicorn` → 只记录并 exit 0（不真的起服务）。

因此本探针只验证**入口路由**（fsguard 是否跑、迁移/uvicorn 是否到达），
不会迁移任何数据库、不写任何 schema。输出只有 argv 分类与退出码，**不含 DSN/口令**。

用法（仓库根）：

    <venv>/bin/python docs/evidence/v11_w3_ep/scripts/probe_entrypoint_dialect.py \
        --out docs/evidence/v11_w3_ep/entrypoint_dialect.json
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
ENTRYPOINT = ROOT / "deploy" / "entrypoint-console.sh"

PY_SHIM = """#!/bin/sh
# 记录型 python shim：fsguard 真跑，迁移脚本只记录
printf 'RUN python %s\\n' "$*" >> "$PROBE_LOG"
case "$1" in
  -m)
    if [ "$2" = "console.db.fsguard" ]; then
      "$PROBE_REAL_PY" "$@"
      code=$?
      printf 'DONE %s python -m console.db.fsguard\\n' "$code" >> "$PROBE_LOG"
      exit "$code"
    fi
    ;;
esac
case "$*" in
  *scripts/migrate_and_bootstrap.py*)
    printf 'DONE 0 python scripts/migrate_and_bootstrap.py (shim)\\n' >> "$PROBE_LOG"
    exit 0
    ;;
esac
exec "$PROBE_REAL_PY" "$@"
"""

UVICORN_SHIM = """#!/bin/sh
printf 'RUN uvicorn %s\\n' "$*" >> "$PROBE_LOG"
printf 'DONE 0 uvicorn (shim)\\n' >> "$PROBE_LOG"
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


def _sanitize(lines: list[str], password: str) -> list[str]:
    """证据尾部摘要保留行文，但把口令换成占位符（绝不落盘真口令）。"""
    if not password:
        return lines
    return [line.replace(password, "<PASSWORD>") for line in lines]


def _run_case(
    label: str, database_url: str, work: Path, real_py: str, password: str = ""
) -> dict[str, object]:
    case_dir = work / label
    case_dir.mkdir(parents=True, exist_ok=True)
    log = case_dir / "entrypoint.log"
    log.write_text("", encoding="utf-8")
    shim_bin = _write_shims(work)
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "FA_DB_FS_GUARD_ENABLED"}}
    env.update(
        {
            "PATH": f"{shim_bin}:{env.get('PATH', '/usr/bin:/bin')}",
            "PROBE_LOG": str(log),
            "PROBE_REAL_PY": real_py,
            "FA_DATABASE_URL": database_url,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    proc = subprocess.run(
        ["sh", str(ENTRYPOINT)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300
    )
    lines = log.read_text(encoding="utf-8").splitlines()
    runs = _sanitize([line[4:] for line in lines if line.startswith("RUN ")], password)
    dones = _sanitize([line[5:] for line in lines if line.startswith("DONE ")], password)
    combined = proc.stdout + proc.stderr
    return {
        "case": label,
        "exit_code": proc.returncode,
        "steps": runs,
        "step_exits": dones,
        "fsguard_invoked": any("console.db.fsguard" in line for line in runs),
        "migrate_invoked": any("migrate_and_bootstrap.py" in line for line in runs),
        "uvicorn_invoked": any(line.startswith("uvicorn") for line in runs),
        "stdout_tail": _sanitize(proc.stdout.strip().splitlines()[-4:], password),
        "stderr_tail": _sanitize(proc.stderr.strip().splitlines()[-4:], password),
        # 入口输出不允许出现口令/userinfo（URL 已换成占位串，这里恒 0；作为回归锚点保留）
        "credential_hits": combined.count(password) if password else 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--dsn-env", default="FA_TEST_PG_URL")
    args = parser.parse_args(argv)

    pg_dsn = (os.environ.get(args.dsn_env) or "").strip()
    if not pg_dsn:
        print(f"缺少 {args.dsn_env}（先 source secret/pg.env）", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="w3ep_probe_") as tmp:
        work = Path(tmp)
        sqlite_url = f"sqlite:///{work / 'console.db'}"
        from sqlalchemy.engine import make_url

        password = make_url(pg_dsn).password or ""
        results = [
            _run_case("pg", pg_dsn, work, sys.executable, password),
            _run_case("sqlite", sqlite_url, work, sys.executable, ""),
        ]

    payload = {
        "probe": "entrypoint-console.sh 方言分流（M-2）",
        "entrypoint": str(ENTRYPOINT),
        "python": sys.executable,
        "note": "python/uvicorn 为记录型 shim；仅 fsguard 真跑，迁移与 uvicorn 不执行",
        "cases": results,
    }
    dumped = json.dumps(payload, ensure_ascii=False, indent=2)
    from sqlalchemy.engine import make_url

    password = make_url(pg_dsn).password or ""
    if password and password in dumped:
        print("FATAL: 证据 JSON 含口令，拒绝落盘", file=sys.stderr)
        return 3
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(dumped + "\n", encoding="utf-8")
    print(dumped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
