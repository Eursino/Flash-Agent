"""检查 smoke 库 sessions 表（401 根因排查，不回显凭据）。"""
import pathlib

from sqlalchemy import create_engine, text

SMOKE = pathlib.Path(__file__).resolve().parent
env = {}
for line in (SMOKE / "smoke.env").read_text().splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        env[k] = v
eng = create_engine(env["FA_DATABASE_URL"])
with eng.connect() as conn:
    rows = conn.execute(text(
        "SELECT id, user_id, created_at, expires_at, revoked_at, last_seen_at "
        "FROM fa_user_sessions ORDER BY created_at DESC LIMIT 8")).fetchall()
    for r in rows:
        print(dict(r._mapping))