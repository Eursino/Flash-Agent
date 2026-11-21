"""审查用：在浏览器之外用同一登录会话决策一条审批（构造 UI 陈旧行 → 409 场景）。"""
import json
import sys
from pathlib import Path

import requests

ORIGIN = 'http://127.0.0.1:5180'
sess = json.loads(Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui/session_admin.json').read_text())
s = requests.Session()
for k, v in sess['cookies'].items():
    s.cookies.set(k, v, domain='127.0.0.1')
approval_id = sys.argv[1]
approved = sys.argv[2].lower() == 'true'
r = s.post(f'{ORIGIN}/api/v1/channels/ch-main/approve',
           json={'approval_id': approval_id, 'approved': approved},
           headers={'X-CSRF-Token': sess['csrf'], 'Origin': ORIGIN}, timeout=15)
print(r.status_code, json.dumps(r.json(), ensure_ascii=False)[:600])
