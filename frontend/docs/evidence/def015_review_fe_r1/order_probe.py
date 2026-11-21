"""校验/认证顺序对照（真实后端）：匿名 + 非法 query/body 谁先返回。"""
import json

import requests

ORIGIN = 'http://127.0.0.1:5180'
api = f'{ORIGIN}/api/v1/channels'

r = requests.get(f'{api}/ch-main/approvals?status=bogus', timeout=10)
print('anon GET bad status:', r.status_code, (r.json().get('error') or {}).get('code'))

r = requests.post(f'{api}/ch-main/approve', json={'approval_id': '', 'approved': True},
                  headers={'Origin': ORIGIN}, timeout=10)
print('anon POST invalid body:', r.status_code, (r.json().get('error') or {}).get('code'),
      [f.get('type') for f in ((r.json().get('error') or {}).get('details') or {}).get('fields', [])])

r = requests.post(f'{api}/ch-main/approve', json={'approval_id': 'x', 'approved': True},
                  headers={'Origin': ORIGIN}, timeout=10)
print('anon POST valid body:', r.status_code, (r.json().get('error') or {}).get('code'))

r = requests.get(f'{api}/ch-main/approvals', timeout=10)
print('anon GET valid:', r.status_code, (r.json().get('error') or {}).get('code'))
