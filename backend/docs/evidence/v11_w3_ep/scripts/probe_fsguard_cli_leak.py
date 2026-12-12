"""B-2 探针：`python -m console.db.fsguard` CLI 是否把 DSN 口令写进 stdout/stderr。

覆盖两条路径（W3-ep 卡的 B-2 与 M-2 语境）：

1. 逃生阀 `FA_DB_FS_GUARD_ENABLED=0` + 真实 PG DSN（带口令）→ guard-disabled WARNING
   与 SKIP 行曾是「原始 DSN」出口，实测 2 处口令命中（fsguard.py:331-338 / :426）；
2. 守卫默认开启 + 真实 PG DSN → fail-closed exit=1（PG 下不当调用会直接拒启动）。

只打印计数与布尔判定，**绝不打印 DSN 或其口令**。
用法（在仓库根、已 source secret/pg.env 并 export FA_TEST_PG_URL 后）：

    <venv>/bin/python docs/evidence/v11_w3_ep/scripts/probe_fsguard_cli_leak.py \
        --out docs/evidence/v11_w3_ep/fsguard_cli_leak.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def _run(url: str, guard_env: str | None) -> dict[str, object]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if guard_env is None:
        env.pop("FA_DB_FS_GUARD_ENABLED", None)
    else:
        env["FA_DB_FS_GUARD_ENABLED"] = guard_env
    proc = subprocess.run(
        [sys.executable, "-m", "console.db.fsguard", "--database-url", url],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    return {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


def _sanitize(line: str, password: str, userinfo: str) -> str:
    """证据里保留行文（便于判读哪一行泄漏），但把口令/userinfo 换成占位符。"""
    out = line.replace(password, "<PASSWORD>") if password else line
    return out.replace(userinfo, "<USERINFO>@") if userinfo else out


def _tail(text: str, password: str, userinfo: str, count: int = 2) -> list[str]:
    return [_sanitize(x, password, userinfo) for x in str(text).strip().splitlines()[-count:]]


def _inspect(result: dict[str, object], password: str, userinfo: str) -> dict[str, object]:
    combined = str(result["stdout"]) + str(result["stderr"])
    return {
        "returncode": result["returncode"],
        "password_hits": combined.count(password) if password else 0,
        "userinfo_hits": combined.count(userinfo) if userinfo else 0,
        "skipped": "SKIP" in str(result["stdout"]),
        "error": "ERROR" in (str(result["stdout"]) + str(result["stderr"])),
        # 尾部摘要（已脱敏）：便于人工判读哪一行泄漏
        "stdout_tail": _tail(result["stdout"], password, userinfo),
        "stderr_tail": _tail(result["stderr"], password, userinfo),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="JSON 证据输出路径")
    parser.add_argument("--dsn-env", default="FA_TEST_PG_URL", help="带口令 PG DSN 的环境变量名")
    args = parser.parse_args(argv)

    dsn = (os.environ.get(args.dsn_env) or "").strip()
    if not dsn:
        print(f"缺少 {args.dsn_env}（先 source secret/pg.env）", file=sys.stderr)
        return 2

    from sqlalchemy.engine import make_url

    parsed = make_url(dsn)
    password = parsed.password or ""
    userinfo = f"{parsed.username}:{parsed.password}@" if parsed.password else ""

    cases = {
        "guard_disabled_pg_dsn": _inspect(_run(dsn, "0"), password, userinfo),
        "guard_enabled_pg_dsn": _inspect(_run(dsn, None), password, userinfo),
    }
    payload = {
        "probe": "fsguard CLI 凭据出口（B-2）",
        "python": sys.executable,
        "cwd": str(ROOT),
        "dsn_kind": f"{parsed.get_backend_name()} (口令长度 {len(password)})",
        "cases": cases,
    }
    # 双保险：证据里不允许出现口令/`user:pass@` 形态
    dumped = json.dumps(payload, ensure_ascii=False, indent=2)
    if password and password in dumped:
        print("FATAL: 证据 JSON 含口令，拒绝落盘", file=sys.stderr)
        return 3
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(dumped + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
