"""打印测试用 PostgreSQL 版本（证据包用；只读一条 ``select version()``）。"""
from __future__ import annotations

import os

from sqlalchemy import create_engine, text

url = os.environ["FA_TEST_PG_URL"]
engine = create_engine(url)
with engine.connect() as conn:
    print(conn.execute(text("select version()")).scalar_one())
