"""v1.1 W3-3 证据脚本公共工具：读 secret/pg.env、建 DSN、脱敏。

纪律：本文件与任何产物**不打印**用户名/口令/主机值；只输出库名与结构化结果。
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from urllib.parse import quote

PROJECT = Path("/opt/data/projects/flash-agent")
ENV_PATH = PROJECT / "secret" / "pg.env"
REPO = PROJECT / ".worktrees" / "t_d3a1286d"
EVIDENCE = REPO / "docs" / "evidence" / "v11_w3_3"
PYTHON = PROJECT / "backend" / "flash-agent-backend" / ".venv" / "bin" / "python"

#: 校验库（docs 草案基线，G5-prep 保留的库）
DRAFT_DB = "flashagent_schema_check"
#: 迁移库（alembic upgrade head 产物；每轮 DROP+CREATE）
MIG_DB = "flashagent_mig_check"


def load_env(path: Path = ENV_PATH) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def conn_kwargs(env: dict[str, str], dbname: str) -> dict:
    kwargs = {
        "host": env["PG_HOST"],
        "port": env["PG_PORT"],
        "dbname": dbname,
        "user": env["PG_OWNER_USER"],
        "password": env["PG_OWNER_PASSWORD"],
        "connect_timeout": 10,
    }
    if env.get("PG_SSLMODE"):
        kwargs["sslmode"] = env["PG_SSLMODE"]
    return kwargs


def dsn(env: dict[str, str], dbname: str) -> str:
    user = quote(env["PG_OWNER_USER"], safe="")
    password = quote(env["PG_OWNER_PASSWORD"], safe="")
    ssl = env.get("PG_SSLMODE", "")
    query = f"?sslmode={ssl}" if ssl else ""
    return (
        f"postgresql+psycopg://{user}:{password}@"
        f"{env['PG_HOST']}:{env['PG_PORT']}/{dbname}{query}"
    )


def redact(text: str, env: dict[str, str]) -> str:
    for key in ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD"):
        value = env.get(key, "")
        if value:
            text = text.replace(value, "<redacted>")
    return text


def password_hits(text: str, env: dict[str, str]) -> list[str]:
    """返回命中的变量名（不返回值本身）。"""
    hits: list[str] = []
    for key in ("PG_OWNER_PASSWORD", "PG_APP_PASSWORD", "PG_BACKUP_PASSWORD"):
        value = env.get(key, "")
        if value and value in text:
            hits.append(key)
    return hits


def run_alembic(env: dict[str, str], dbname: str, *args: str) -> dict:
    """在仓库 worktree 里跑 alembic（DSN 只经环境变量传递，不进命令行/日志）。"""
    child_env = dict(os.environ)
    child_env["FA_DATABASE_URL"] = dsn(env, dbname)
    child_env["PYTHONPATH"] = str(REPO)
    proc = subprocess.run(
        [str(PYTHON), "-m", "alembic", *args],
        cwd=str(REPO),
        env=child_env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    return {
        "args": list(args),
        "returncode": proc.returncode,
        "stdout": redact(proc.stdout, env),
        "stderr": redact(proc.stderr, env),
    }


def write_json(name: str, payload: dict) -> Path:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE / name
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path
