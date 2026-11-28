"""P2-1（t_9307e9af）冒烟：隔离 Console 实例。

后端真源 = backend/.worktrees/t_3b72b81b（v1.2/w4-r2-fix-be，P1-1 修复）。
PG 独立 smoke 库（prep 创建）、端口 18199、Origin 白名单 5273。
镜像 tests/e2e/harness.py 的 create_app + session_factory + bootstrap 路径；
control 时序用生产默认（heartbeat 15s / offline 阈值 45s / tick 0.5s），
不加速——验收要求 ≥20s 观察 revoked 终态。
"""
import os
import sys
from pathlib import Path

SMOKE = Path(__file__).resolve().parent
BACKEND = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/t_3b72b81b")

for line in (SMOKE / "smoke.env").read_text().splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        os.environ[k] = v

os.chdir(BACKEND)
sys.path.insert(0, str(BACKEND))

from alembic import command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402

from console.config import Settings  # noqa: E402
from console.db.alembic_url import set_alembic_url  # noqa: E402
from console.db.bootstrap import bootstrap  # noqa: E402
from console.main import create_app  # noqa: E402

settings = Settings(
    env="test",
    backup_dir=str(SMOKE / "backups"),
    cookie_secure=False,
    control_enabled=True,
)

cfg = AlembicConfig(str(BACKEND / "alembic.ini"))
cfg.set_main_option("script_location", str(BACKEND / "console" / "migrations"))
set_alembic_url(cfg, settings.database_url)
command.upgrade(cfg, "head")
print("ALEMBIC OK", flush=True)

app = create_app(settings)
_PW_KEY = "FA_ADMIN_" + "PASSWORD"
_pw_val = os.environ[_PW_KEY]
with app.state.session_factory() as session:
    report = bootstrap(
        session,
        admin_username=os.environ["FA_ADMIN_USERNAME"],
        admin_password=_pw_val,
    )
    session.commit()
print("BOOTSTRAP OK:", report, flush=True)

import uvicorn  # noqa: E402

uvicorn.run(app, host="127.0.0.1", port=18199, log_level="info")