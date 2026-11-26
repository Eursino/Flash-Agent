"""核对 pg_locks 里 bigint advisory lock 的 (classid, objid) 编码 == 固定 key。"""

from __future__ import annotations

import os

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

KEY = 0x46414D4947524154


def main() -> int:
    base = os.environ["FA_TEST_PG_URL"]
    engine = create_engine(base, poolclass=NullPool, future=True)
    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    holder.execute(text("SELECT pg_advisory_lock(CAST(:k AS bigint))"), {"k": KEY})
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as probe:
        rows = probe.execute(
            text(
                "SELECT classid, objid, objsubid, granted, "
                "((classid::bigint << 32) | objid::bigint) AS decoded "
                "FROM pg_locks WHERE locktype = 'advisory'"
            )
        ).all()
        for row in rows:
            print(dict(row._mapping))
        contended = probe.execute(
            text("SELECT pg_try_advisory_lock(CAST(:k AS bigint))"), {"k": KEY}
        ).scalar_one()
        print("second try got lock?:", contended)
    holder.execute(text("SELECT pg_advisory_unlock(CAST(:k AS bigint))"), {"k": KEY})
    holder.close()
    engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
