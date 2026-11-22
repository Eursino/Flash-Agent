"""M-1 冒烟后置 wire 断言：新建版本必须绑定 runtime 作用域新模板，绝非全局 company-default。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

SCRATCH = Path('/opt/data/profiles/frontend_dev/cache/scratch/def017_m1')
EV = Path('/opt/data/projects/flash-agent/frontend/flash-agent-frontend/docs/evidence/def017_fe_m1')
creds = json.loads((SCRATCH / 'creds.json').read_text())
ids = json.loads((SCRATCH / 'seed_ids.json').read_text())
BASE = 'http://127.0.0.1:18099'
ORIGIN = 'http://127.0.0.1:5173'

wire = {}
with httpx.Client(base_url=BASE, timeout=20) as c:
    login = c.post('/api/v1/auth/login',
                   json={'username': 'admin', 'password': creds['admin_password']},
                   headers={'Origin': ORIGIN})
    assert login.status_code == 200, login.text
    h = {'X-CSRF-Token': login.json()['data']['csrf_token'], 'Origin': ORIGIN}

    tpls = c.get('/api/v1/config-templates', params={'page_size': 100}, headers=h)
    assert tpls.status_code == 200, tpls.text
    titems = tpls.json()['items']
    wire['templates'] = [{'id': t['id'], 'name': t['name'], 'scope_type': t['scope_type'], 'scope_id': t['scope_id']} for t in titems]
    assert len(titems) == 2, titems
    new_tpl = [t for t in titems if t['name'] == 'm1-闭环模板']
    assert len(new_tpl) == 1, titems
    new_tpl = new_tpl[0]
    assert new_tpl['scope_type'] == 'runtime' and new_tpl['scope_id'] == ids['runtime_id'], new_tpl

    vers = c.get('/api/v1/config-versions', params={'page_size': 100}, headers=h)
    assert vers.status_code == 200, vers.text
    vitems = vers.json()['items']
    wire['versions'] = [{'id': v['id'], 'template_id': v['template_id'], 'version_no': v['version_no'],
                         'status': v['status'], 'change_summary': v['change_summary']} for v in vitems]
    assert len(vitems) == 2, vitems
    new_ver = [v for v in vitems if v['change_summary'].startswith('M-1 修复真实后端冒烟')]
    assert len(new_ver) == 1, vitems
    new_ver = new_ver[0]
    # 核心断言：绑定的是 runtime 作用域新模板，而非全局 company-default
    assert new_ver['template_id'] == new_tpl['id'], new_ver
    assert new_ver['template_id'] != ids['tpl_global'], new_ver
    assert new_ver['status'] == 'draft' and new_ver['version_no'] == 1, new_ver
    wire['assert'] = {
        'new_version_template_id': new_ver['template_id'],
        'new_template_scope': {'scope_type': new_tpl['scope_type'], 'scope_id': new_tpl['scope_id']},
        'global_template_id_NOT_bound': ids['tpl_global'],
        'result': 'PASS — 版本绑定 runtime 作用域新模板，未静默回退全局 company-default',
    }

(EV / '06_wire_verify.json').write_text(json.dumps(wire, ensure_ascii=False, indent=2))
print(json.dumps(wire['assert'], ensure_ascii=False, indent=2))
print('WIRE VERIFY PASS')
