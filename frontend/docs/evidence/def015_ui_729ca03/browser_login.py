"""经真实 Console 登录取得会话/CSRF Cookie，供浏览器注入（不在浏览器键入口令）。"""
import json
from pathlib import Path
import httpx

HERE = Path(__file__).resolve().parent
creds = json.loads((HERE / 'probe_creds.json').read_text())
ORIGIN = 'http://127.0.0.1:5173'
BASE = 'http://127.0.0.1:8000'

out = {}
for user in ('admin', 'viewer', 'tester'):
    with httpx.Client(base_url=BASE) as c:
        r = c.post('/api/v1/auth/login',
                   json={'username': user, 'password': creds[f'{user}_password']},
                   headers={'Origin': ORIGIN})
        assert r.status_code == 200, (user, r.status_code, r.text)
        data = r.json()['data']
        out[user] = {
            'csrf_token': data['csrf_token'],
            'cookies': {k: v for k, v in r.cookies.items()},
        }
(HERE / 'browser_cookies.json').write_text(json.dumps(out, ensure_ascii=False, indent=2))
print('LOGIN_OK', {u: sorted(v['cookies'].keys()) for u, v in out.items()})
