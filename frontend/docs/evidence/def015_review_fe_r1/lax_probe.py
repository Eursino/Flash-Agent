"""pydantic lax-mode 对照探针：真实后端 vs mock 镜像（mock 代码静态判定）。"""
import json
from pathlib import Path

import requests

ORIGIN = 'http://127.0.0.1:5180'
sess = json.loads(Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui/session_admin.json').read_text())
s = requests.Session()
for k, v in sess['cookies'].items():
    s.cookies.set(k, v, domain='127.0.0.1')

cases = [
    ('approved=true(字符串)', {'approval_id': 'no-such', 'approved': 'true'}),
    ('approved=1(整数)', {'approval_id': 'no-such', 'approved': 1}),
    ('approved=yes(字符串)', {'approval_id': 'no-such', 'approved': 'yes'}),
    ('timeout_seconds="10"(字符串)', {'approval_id': 'no-such', 'approved': True, 'timeout_seconds': '10'}),
    ('approval_id=123(整数)', {'approval_id': 123, 'approved': True}),
    ('body=字符串', 'oops'),
    ('body=数组', [1, 2]),
    ('多余额外键', {'approval_id': 'no-such', 'approved': True, 'bogus': 1}),
]
for label, body in cases:
    r = s.post(f'{ORIGIN}/api/v1/channels/ch-main/approve', json=body,
               headers={'X-CSRF-Token': sess['csrf'], 'Origin': ORIGIN}, timeout=15)
    data = r.json()
    err = data.get('error') or {}
    types = [f.get('type') for f in (err.get('details') or {}).get('fields', [])]
    print(f'{label}: http={r.status_code} code={err.get("code") or data.get("data", {}).get("status")} types={types}')
