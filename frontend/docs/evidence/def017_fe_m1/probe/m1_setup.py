"""DEF-017 M-1 冒烟：一次性隔离库 migrate + bootstrap（凭据随机生成，仅存 scratch，收尾即删）。"""
from __future__ import annotations

import json
import os
import secrets
import string
import sys
from pathlib import Path

ROOT = Path('/opt/data/projects/flash-agent/backend/flash-agent-backend')
SCRATCH = Path('/opt/data/profiles/frontend_dev/cache/scratch/def017_m1')
DB_PATH = SCRATCH / 'smoke.db'
DB_URL = f'sqlite:///{DB_PATH}'

os.environ['FA_DATABASE_URL'] = DB_URL
os.environ['FA_DB_FS_GUARD_ENABLED'] = '0'  # scratch 在 NFS，仅限一次性冒烟库
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

alphabet = string.ascii_letters + string.digits
admin_pw = 'M1smoke-' + ''.join(secrets.choice(alphabet) for _ in range(16))
master_key = ''.join(secrets.choice(alphabet) for _ in range(48))
os.environ['FA_MASTER_KEY'] = master_key

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

cfg = Config(str(ROOT / 'alembic.ini'))
cfg.set_main_option('script_location', str(ROOT / 'console' / 'migrations'))
command.upgrade(cfg, 'head')
print('alembic upgrade head OK')

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from console.db.bootstrap import bootstrap  # noqa: E402

engine = create_engine(DB_URL)
Session = sessionmaker(bind=engine)
with Session() as session:
    report = bootstrap(session, admin_username='admin', admin_password=admin_pw)
    session.commit()
    print(f'bootstrap: roles={report.roles_created} admin_created={report.admin_created}')

(SCRATCH / 'creds.json').write_text(json.dumps({
    'admin_password': admin_pw, 'master_key': master_key, 'db_url': DB_URL,
}))
print(f'SETUP OK db={DB_PATH}')
