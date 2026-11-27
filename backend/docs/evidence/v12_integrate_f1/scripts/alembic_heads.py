"""迁移链体检：heads / bases / 全链 down_revision（本卡：0017 单 head，down=0016）。

用法：PYTHONPATH=<repo> python docs/evidence/v12_integrate_f1/scripts/alembic_heads.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from alembic.config import Config  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402


def main() -> int:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "console" / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    print("heads =", heads)
    print("bases =", script.get_bases())
    for revision in script.walk_revisions():
        print(f"{revision.revision:40s} <- {revision.down_revision}")
    rev = script.get_revision("0017_operation_type_provision")
    ok = heads == ["0017_operation_type_provision"] and rev.down_revision == "0016_node_docker_tls"
    print("CHAIN_OK =", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
