"""DEF-017 M-1 冒烟：18099 隔离 uvicorn（凭据仅从 scratch/creds.json 读取，不回显）。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path('/opt/data/projects/flash-agent/backend/flash-agent-backend')
SCRATCH = Path('/opt/data/profiles/frontend_dev/cache/scratch/def017_m1')
creds = json.loads((SCRATCH / 'creds.json').read_text())
os.environ.update({
    'FA_DATABASE_URL': creds['db_url'],
    'FA_DB_FS_GUARD_ENABLED': '0',
    'FA_MASTER_KEY': creds['master_key'],
    'FA_BOOTSTRAP_ADMIN_USERNAME': 'admin',
    'FA_BOOTSTRAP_ADMIN_PASSWORD': creds['admin_password'],
    'FA_ALLOWED_ORIGINS': 'http://localhost:5173,http://127.0.0.1:5173',
})
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

uvicorn.run('console.main:app', host='127.0.0.1', port=18099, log_level='info')
