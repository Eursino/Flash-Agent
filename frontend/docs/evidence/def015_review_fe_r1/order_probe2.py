"""权限与 body 校验顺序（真实后端）：无全局写的账号 + 非法 body → 期望 400（先校验）。"""
import json
from pathlib import Path

import requests

ORIGIN = 'http://127.0.0.1:5180'
sess = json.loads(Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui/session_scopeadmin.json').read_text())
s = requests.Session()
for k, v in sess['cookies'].items():
    s.cookies.set(k, v, domain='127.0.0.1')

r = s.post(f'{ORIGIN}/api/v1/channels/ch-main/approve', json={'approval_id': '', 'approved': True},
           headers={'X-CSRF-Token': sess['csrf'], 'Origin': ORIGIN}, timeout=10)
print('scopeadmin invalid body:', r.status_code, (r.json().get('error') or {}).get('code'),
      [f.get('type') for f in ((r.json().get('error') or {}).get('details') or {}).get('fields', [])])

r = s.post(f'{ORIGIN}/api/v1/channels/ch-main/approve', json={'approval_id': 'x', 'approved': True},
           headers={'X-CSRF-Token': sess['csrf'], 'Origin': ORIGIN}, timeout=10)
print('scopeadmin valid body:', r.status_code, (r.json().get('error') or {}).get('code'),
      (r.json().get('error') or {}).get('message'))

r = s.get(f'{ORIGIN}/api/v1/channels/ch-main/approvals?status=bogus', timeout=10)
print('scopeadmin bad query:', r.status_code, (r.json().get('error') or {}).get('code'))
