"""M-1 证据真秘密值扫描：creds.json 中的口令/主密钥不得出现在任何证据文件。"""
from __future__ import annotations

import json
from pathlib import Path

SCRATCH = Path('/opt/data/profiles/frontend_dev/cache/scratch/def017_m1')
EV = Path('/opt/data/projects/flash-agent/frontend/flash-agent-frontend/docs/evidence/def017_fe_m1')
creds = json.loads((SCRATCH / 'creds.json').read_text())
secrets = [creds['admin_password'], creds['master_key']]

hits = []
for f in sorted(EV.rglob('*')):
    if not f.is_file():
        continue
    try:
        data = f.read_bytes()
    except OSError:
        continue
    for s in secrets:
        if s.encode() in data:
            hits.append((str(f), 'REDACTED-SECRET'))
print('files_scanned=', len([f for f in EV.rglob('*') if f.is_file()]))
print('hits=', hits)
print('SCAN CLEAN' if not hits else 'SCAN FAILED')
