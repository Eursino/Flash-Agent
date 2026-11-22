"""M-1 冒烟前置断言 + 记录种子 id（列表端点为裸 Page 信封，无 data 包裹）。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

SCRATCH = Path('/opt/data/profiles/frontend_dev/cache/scratch/def017_m1')
creds = json.loads((SCRATCH / 'creds.json').read_text())
BASE = 'http://127.0.0.1:18099'
ORIGIN = 'http://127.0.0.1:5173'
IDS = {
    'runtime_id': '9a6f7bf6-53a0-4edd-a9b0-1daf095eb004',
    'tpl_global': '984bc9fa-1685-481a-996d-dc842991685b',
    'ver_global': '08d5133d-95ba-4f93-b749-7deab4b07525',
}

with httpx.Client(base_url=BASE, timeout=20) as c:
    login = c.post('/api/v1/auth/login',
                   json={'username': 'admin', 'password': creds['admin_password']},
                   headers={'Origin': ORIGIN})
    assert login.status_code == 200, login.text
    h = {'X-CSRF-Token': login.json()['data']['csrf_token'], 'Origin': ORIGIN}
    lst = c.get('/api/v1/config-templates', params={'page_size': 100}, headers=h)
    assert lst.status_code == 200, lst.text
    body = lst.json()
    items = body.get('items', body.get('data', {}).get('items'))
    assert len(items) == 1 and items[0]['scope_type'] == 'global', items
    assert items[0]['id'] == IDS['tpl_global']
    rt_tpls = [t for t in items if t['scope_type'] == 'runtime' and t['scope_id'] == IDS['runtime_id']]
    assert rt_tpls == [], rt_tpls
    vers = c.get('/api/v1/config-versions', params={'page_size': 100}, headers=h)
    assert vers.status_code == 200, vers.text
    vitems = vers.json().get('items', [])
    assert len(vitems) == 1 and vitems[0]['template_id'] == IDS['tpl_global'], vitems
    print('precondition OK: templates_total=1(global company-default) runtime_scope_templates=0 versions=1(global draft v1)')

(SCRATCH / 'seed_ids.json').write_text(json.dumps(IDS))
print('SEED IDS RECORDED')
