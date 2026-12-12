"""m-4 证据：SQLite ``PRAGMA user_version`` 与 alembic head 的语义对齐（baseline vs fix）。

口径（修复后）：**head 号 == user_version**，只在 SQLite 分支写 PRAGMA；
PG 的版本事实源仍是 ``alembic_version``（不写 user_version）。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from alembic import command
from _probe_common import TREE, alembic_config, migrate, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
CASE = "m4_user_version"


def _read(db: Path) -> dict[str, Any]:
    with sqlite3.connect(db) as conn:
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        try:
            head = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        except sqlite3.Error:
            head = None
    return {"user_version": user_version, "alembic_head": head}


def main() -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp())
    db = tmp / "probe.db"
    url = f"sqlite:///{db}"
    migrate(url, "head")
    at_head = _read(db)

    # 逐步降级：0014 → 0013 → 0012，观察 user_version 是否跟随
    command.downgrade(alembic_config(url), "-1")
    at_0013 = _read(db)
    command.downgrade(alembic_config(url), "-1")
    at_0012 = _read(db)

    aligned = at_head["user_version"] == int(str(at_head["alembic_head"])[:4])
    return {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "at_head": at_head,
        "after_downgrade_1": at_0013,
        "after_downgrade_2": at_0012,
        "user_version_matches_head_number": aligned,
        "declared_convention": "SQLite user_version 跟随 alembic head（0014 ⇒ 14）；PG 不写 user_version",
    }


if __name__ == "__main__":
    payload = main()
    path = write_json(f"{CASE}_{LABEL}.json", payload)
    print(
        f"[probe] {CASE} {LABEL}: head={payload['at_head']['alembic_head']} "
        f"user_version={payload['at_head']['user_version']} aligned="
        f"{payload['user_version_matches_head_number']} -> {path}"
    )
