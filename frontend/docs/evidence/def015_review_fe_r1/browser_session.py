"""为浏览器会话取真实后端 Cookie（不在浏览器里输入密码；凭据只用于本次审查，用后删除）。"""
import json
import sys
from pathlib import Path

import requests

ORIGIN = 'http://127.0.0.1:5180'
CREDS = json.loads(Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui/creds.json').read_text())
user = sys.argv[1]
pw = CREDS['admin_password'] if user == 'admin' else CREDS['scope_password']

s = requests.Session()
r = s.post(f'{ORIGIN}/api/v1/auth/login', json={'username': user, 'password': pw},
           headers={'Origin': ORIGIN}, timeout=10)
print('login', r.status_code)
data = r.json()['data']
cookies = {c.name: c.value for c in s.cookies}
print('cookies', sorted(cookies))
out = {'csrf': data['csrf_token'], 'cookies': cookies,
       'me': data['user'], 'ids': CREDS['ids']}
Path(f'/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui/session_{user}.json').write_text(
    json.dumps(out, ensure_ascii=False, indent=1))
print('csrf_len', len(out['csrf']))
print('grants', json.dumps(data['user'].get('grants'), ensure_ascii=False))
print('permissions_n', len(data['user'].get('permissions') or []))
print('roles', data['user'].get('roles'))
