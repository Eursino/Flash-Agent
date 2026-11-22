"""DEF-017 M-1 冒烟种子：真实 HTTP API 造「全局 company-default 模板 + 全局草稿 v1，
runtime-m1 作用域 0 模板」场景（镜像审查报告 §5 M-1 复现前置）。凭据仅从 scratch 读取。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

SCRATCH = Path('/opt/data/profiles/frontend_dev/cache/scratch/def017_m1')
creds = json.loads((SCRATCH / 'creds.json').read_text())
BASE = 'http://127.0.0.1:18099'
ORIGIN = 'http://127.0.0.1:5173'

BODY = {
    'schema_version': '1.0',
    'runner': {
        'engine': 'flash', 'mode': 'fast_tool', 'max_model_calls': 2,
        'max_tool_rounds': 1, 'max_recovery_calls': 0,
        'finalize_on_exhaustion': False, 'timeout_seconds': 60,
    },
    'provider': {
        'base_url': 'http://mock-llm:8090/v1', 'model': 'mock-small',
        'temperature': 0.2, 'max_tokens': 1024,
    },
    'tools': {'allowed': [], 'denied': [], 'max_tools_per_request': 16},
}


def main() -> int:
    with httpx.Client(base_url=BASE, timeout=20) as c:
        login = c.post('/api/v1/auth/login',
                       json={'username': 'admin', 'password': creds['admin_password']},
                       headers={'Origin': ORIGIN})
        assert login.status_code == 200, login.text
        csrf = login.json()['data']['csrf_token']
        h = {'X-CSRF-Token': csrf, 'Origin': ORIGIN}

        rt = c.post('/api/v1/runtimes', json={'name': 'runtime-m1-空作用域'}, headers=h)
        assert rt.status_code == 201, rt.text
        rt_id = rt.json()['data']['id']
        print(f'runtime_id={rt_id}')

        tpl = c.post('/api/v1/config-templates',
                     json={'name': 'company-default', 'scope_type': 'global', 'scope_id': '', 'body': BODY},
                     headers=h)
        assert tpl.status_code == 201, tpl.text
        tpl_global = tpl.json()['data']['id']
        print(f'tpl_global={tpl_global}')

        ver = c.post('/api/v1/config-versions',
                     json={'template_id': tpl_global, 'body': BODY, 'change_summary': '公司默认（全局）'},
                     headers=h)
        assert ver.status_code == 201, ver.text
        ver_global = ver.json()['data']['id']
        print(f'ver_global={ver_global} version_no={ver.json()["data"]["version_no"]}')

        # 断言前置：runtime 作用域 0 模板（全量列表仅全局 1 条）
        lst = c.get('/api/v1/config-templates', params={'page_size': 100}, headers=h)
        assert lst.status_code == 200, lst.text
        items = lst.json()['data']['items']
        assert len(items) == 1 and items[0]['scope_type'] == 'global', items
        rt_tpls = [t for t in items if t['scope_type'] == 'runtime' and t['scope_id'] == rt_id]
        assert rt_tpls == [], rt_tpls
        print(f'precondition OK: templates_total=1 runtime_scope_templates=0')

    (SCRATCH / 'seed_ids.json').write_text(json.dumps({
        'runtime_id': rt_id, 'tpl_global': tpl_global, 'ver_global': ver_global,
    }))
    print('SEED OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
