"""B-1 证据：启动日志是否把 PG 口令打印出来（baseline @036dbb8 vs fix）。

用法（两个树各跑一次）：
    cd <tree> && PROBE_TREE=<tree> PROBE_LABEL=baseline PYTHONPATH=<tree> \
        <venv>/python /opt/data/projects/flash-agent/docs/evidence/v11_w3_fix/probes/probe_b1_startup_log.py
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from _probe_common import (
    TREE,
    capture_logger,
    contains_secret,
    isolated_schema,
    load_pg_env,
    mask,
    migrate,
    schema_url,
    write_json,
)

LABEL = os.environ.get("PROBE_LABEL", "unknown")
# 测试服务器是明文连接：与 PG 矩阵同口径（conftest 也自动设置）
os.environ.setdefault("FA_ALLOW_INSECURE_PG", "1")

from fastapi.testclient import TestClient  # noqa: E402

from console.config import Settings  # noqa: E402
from console.main import create_app  # noqa: E402
from tests.conftest import ADMIN_PASSWORD  # noqa: E402

CASE = "b1_startup_log"


def main() -> dict:
    password = load_pg_env()["PG_OWNER_PASSWORD"]
    with isolated_schema("w3fix_b1") as schema:
        url = schema_url(schema)
        migrate(url, "head")
        settings = Settings(
            env="test",
            database_url=url,
            backup_dir=str(Path(tempfile.mkdtemp()) / "backups"),
            session_secret="probe-secret-key-with-at-least-32-chars",
            session_ttl_seconds=3600,
            cookie_secure=False,
            allowed_origins="http://localhost:5173",
            login_rate_limit_window=60,
            login_rate_limit_max=5,
            bootstrap_admin_username="admin",
            bootstrap_admin_password=ADMIN_PASSWORD,
            db_fs_guard_enabled=False,
        )
        with capture_logger() as collector:
            app = create_app(settings)
            with TestClient(app):
                pass

    lines = [line for line in collector.messages if "FlashAgent Console 启动" in line]
    line = lines[-1] if lines else ""
    dsn_part = line.split("db=", 1)[1] if "db=" in line else ""
    offset = line.find(password) if line else -1
    return {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "startup_line_captured": bool(line),
        "startup_line_masked": mask(line),
        "password_leaked_into_startup_log": contains_secret(line),
        "password_occurrences": line.count(password) if line else 0,
        "password_offset_in_line": offset,
        "password_length": len(password) if offset >= 0 else 0,
        "userinfo_present_in_db_field": "@" in dsn_part,
        "query_string_visible_in_db_field": "sslmode" in dsn_part,
        "log_line_count": len(collector.messages),
    }


if __name__ == "__main__":
    result = main()
    path = write_json(f"{CASE}_{LABEL}.json", result)
    print(f"[probe] {CASE} {LABEL}: leaked={result['password_leaked_into_startup_log']} "
          f"userinfo={result['userinfo_present_in_db_field']} -> {path}")
