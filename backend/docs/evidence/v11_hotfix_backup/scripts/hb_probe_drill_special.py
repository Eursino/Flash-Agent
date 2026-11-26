"""HOTFIX-BACKUP 端到端：scripts/backup_restore_drill.py 对「口令含特殊字符」角色跑演练。

- 通过环境变量传 DSN（不进 argv）；
- 角色仅授予 CREATEDB（演练脚本要建临时库）；
- 结束时删角色（脚本自清临时库）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

REPO = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
    "/opt/data/projects/flash-agent/backend/flash-agent-backend"
)
SCRATCH = Path("/opt/data/profiles/backend_dev/cache/scratch")
SPECIAL_PASSWORD = "Pa$$ w0rd-%:@/?#&+!=~ z"

env_vars = {}
for line in Path("/opt/data/projects/flash-agent/secret/pg.env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env_vars[k] = v

import psycopg
from psycopg import sql

tag = uuid.uuid4().hex[:8]
role = f"fa_drill_sp_{tag}"
admin_kwargs = {
    "host": env_vars["PG_HOST"],
    "port": int(env_vars["PG_PORT"]),
    "user": env_vars["PG_OWNER_USER"],
    "password": env_vars["PG_OWNER_PASSWORD"],
    "dbname": "postgres",
    "connect_timeout": 10,
    "sslmode": "disable",
}

with psycopg.connect(**admin_kwargs) as admin:
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(
            sql.SQL("CREATE ROLE {} LOGIN CREATEDB PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(SPECIAL_PASSWORD)
            )
        )

from sqlalchemy.engine import make_url

base = make_url(
    f"postgresql+psycopg://{env_vars['PG_OWNER_USER']}:{env_vars['PG_OWNER_PASSWORD']}"
    f"@{env_vars['PG_HOST']}:{env_vars['PG_PORT']}/postgres?sslmode=disable"
)
dsn = base.set(username=role, password=SPECIAL_PASSWORD).render_as_string(hide_password=False)

workdir = SCRATCH / f"drill-{tag}"
report_path = SCRATCH / f"drill_report_{tag}.json"
env = {
    **os.environ,
    "FA_TEST_PG_URL": dsn,
    "FA_ALLOW_INSECURE_PG": "1",
    "FA_PG_DUMP_BIN": "docker exec -i -e PGPASSWORD fa-hotfix-pgcli pg_dump",
    "FA_PG_RESTORE_BIN": "docker exec -i -e PGPASSWORD fa-hotfix-pgcli pg_restore",
    # 锚定解释器的 import 路径到被验证的代码树（否则 .venv 里的 editable 安装会盖掉基线）
    "PYTHONPATH": str(REPO) + (":" + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
}
env.pop("FA_DATABASE_URL", None)

try:
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "backup_restore_drill.py"),
            "--workdir", str(workdir),
            "--report", str(report_path),
        ],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    print("drill rc:", proc.returncode)
    print("--- stdout tail ---")
    print("\n".join([ln for ln in proc.stdout.splitlines() if ln.strip()][-40:]))
    print("--- stderr tail ---")
    print("\n".join([ln for ln in proc.stderr.splitlines() if ln.strip()][-15:]))
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        print("passed:", report.get("passed"))
        print("checks failed:", [c["check"] for c in report.get("checks", []) if not c["passed"]])
        print("backup:", {k: report.get("backup", {}).get(k) for k in ("file_path", "size_bytes", "server_version")})
        print("restore:", {k: report.get("restore", {}).get(k) for k in ("target_database", "table_count", "alembic_head")})
    else:
        print("NO REPORT")
finally:
    with psycopg.connect(**admin_kwargs) as admin:
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
    print("role dropped:", role)
