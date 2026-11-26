"""生成 PG 测试环境变量文件（含 FA_TEST_PG_URL / docker 内 pg_dump 前缀）。"""
from __future__ import annotations

from pathlib import Path

env = {}
for line in Path("/opt/data/projects/flash-agent/secret/pg.env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k] = v

owner_pw = env["PG_OWNER_PASSWORD"]
host = env["PG_HOST"]
port = env["PG_PORT"]
user = env["PG_OWNER_USER"]

lines = [
    "export FA_TEST_DB_DIALECT=postgres",
    f'export FA_TEST_PG_URL="postgresql+psycopg://{user}:{owner_pw}@{host}:{port}/flashagent?sslmode=disable"',
    'export FA_PG_DUMP_BIN="docker exec -i -e PGPASSWORD fa-hotfix-pgcli pg_dump"',
    'export FA_PG_RESTORE_BIN="docker exec -i -e PGPASSWORD fa-hotfix-pgcli pg_restore"',
]
out = Path("/opt/data/profiles/backend_dev/cache/scratch/pg_test_env.sh")
out.write_text("\n".join(lines) + "\n", encoding="utf-8")
out.chmod(0o600)
print("written", out, "lines", len(lines))
