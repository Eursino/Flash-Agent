"""设计名入口（``02_skill_model.md`` §8 写的 ``scripts/import_legacy_skills.py``）。

实现与语义完全在 ``scripts/backfill_skill_model.py`` / 
``console/services/skill_backfill_service.py``；本文件只做名称转发，避免文档与
运维手册里的两个名字出现两套实现（回归风险）。

用法与退出码见 ``python scripts/backfill_skill_model.py --help``。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from backfill_skill_model import main  # noqa: E402

if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
