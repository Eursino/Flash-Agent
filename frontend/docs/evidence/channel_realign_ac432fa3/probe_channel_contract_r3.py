"""t_ac432fa3 真实后端通道契约再对齐探针（非 mock，隔离 scratch DB）。
覆盖：settings-schema 15 键 / runtime 归属 0-1-多规则 / 404 / 422 / bot 409 /
未知键 400 / endpoint ws-wss 400 文案 / 上限 16 / effective 按归属过滤。
凭据从 probe_creds.json 读取（600），证据 JSON 不含任何敏感值。
"""
import json
import os
import sys

import httpx

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = 'http://127.0.0.1:8000/api/v1'
ORIGIN = 'http://localhost:5173'
creds = json.load(open(os.path.join(HERE, 'probe_creds.json')))

results = []


def record(case_id, desc, ok, detail):
    results.append({'id': case_id, 'desc': desc, 'pass': bool(ok), 'detail': detail})
    print(('PASS' if ok else 'FAIL'), case_id, desc, '|', json.dumps(detail, ensure_ascii=False)[:220])


def err_detail(r):
    try:
        e = r.json().get('error', {})
        return {'status': r.status_code, 'code': e.get('code'), 'message': e.get('message')}
    except Exception:
        return {'status': r.status_code, 'raw': r.text[:200]}


def items(r):
    """列表信封为平铺 {items,total,...}（B-12），兼容 data 包裹形态。"""
    j = r.json()
    return (j.get('data') or j)['items']


with httpx.Client(base_url=BASE, timeout=30, headers={'Origin': ORIGIN}) as c:
    login = c.post('/auth/login', json={'username': creds['username'], 'password': creds['password']})
    assert login.status_code == 200, f'login failed: {login.status_code}'
    csrf = login.json()['data']['csrf_token']
    W = {'X-CSRF-Token': csrf}  # 写请求头（cookie 由 client 自动携带）

    # ---------- A. settings-schema ----------
    r = c.get('/channels/settings-schema')
    schema = r.json()['data']
    wecom = schema['channel_types']['wecom']['keys']
    keys = sorted(wecom.keys())
    deprecated = sorted(k for k, v in wecom.items() if v.get('deprecated'))
    active = [k for k in keys if k not in deprecated]
    lcu = wecom['long_connection_url']
    rec = wecom['reconnect_max_seconds']
    record('A1', 'settings-schema 200 且 wecom 15 键=13 有效+2 deprecated',
           r.status_code == 200 and len(keys) == 15 and len(active) == 13 and deprecated == ['agent_id', 'app_id'],
           {'status': r.status_code, 'n_keys': len(keys), 'active': len(active), 'deprecated': deprecated})
    record('A2', 'long_connection_url 仅 ws/wss；reconnect_max_seconds 1~30',
           lcu.get('schemes') == ['ws', 'wss'] and rec.get('minimum') == 1 and rec.get('maximum') == 30,
           {'schemes': lcu.get('schemes'), 'reconnect_range': [rec.get('minimum'), rec.get('maximum')]})

    # ---------- B. 归属生命周期 0 → 1 → 多 ----------
    r = c.get('/runtimes', params={'page': 1, 'page_size': 100})
    n0 = len(items(r))
    record('B0', '初始 0 个 Runtime', r.status_code == 200 and n0 == 0, {'status': r.status_code, 'count': n0})

    def mk_channel(name, bot_id, extra=None, settings_extra=None):
        settings = {'bot_id': bot_id, 'long_connection_url': 'wss://openws.work.weixin.qq.com'}
        if settings_extra:
            settings.update(settings_extra)
        body = {'name': name, 'channel_type': 'wecom', 'settings': settings}
        if extra:
            body.update(extra)
        return c.post('/channels', json=body, headers=W)

    r = mk_channel('r3-零runtime', 'bot-r3-0')
    ch_null = r.json().get('data', {}) if r.status_code == 201 else {}
    record('B1', '0 Runtime 省略归属 → 201 且 runtime_id=null',
           r.status_code == 201 and ch_null.get('runtime_id') is None,
           {'status': r.status_code, 'runtime_id': ch_null.get('runtime_id'), **(err_detail(r) if r.status_code != 201 else {})})

    r = c.post('/runtimes', json={'name': 'r3-rt-a'}, headers=W)
    rt_a = r.json()['data']['id']
    record('B2', '创建 Runtime A → 201', r.status_code == 201, {'status': r.status_code, 'id': rt_a})

    r = mk_channel('r3-单runtime自动', 'bot-r3-1')
    ch_auto = r.json().get('data', {}) if r.status_code == 201 else {}
    record('B3', '恰好 1 Runtime 省略归属 → 201 自动归属 A',
           r.status_code == 201 and ch_auto.get('runtime_id') == rt_a,
           {'status': r.status_code, 'runtime_id': ch_auto.get('runtime_id'), 'expect': rt_a})

    r = c.post('/runtimes', json={'name': 'r3-rt-b'}, headers=W)
    rt_b = r.json()['data']['id']
    record('B4', '创建 Runtime B → 201', r.status_code == 201, {'status': r.status_code, 'id': rt_b})

    r = mk_channel('r3-多runtime缺归属', 'bot-r3-2')
    d = err_detail(r)
    record('B5', '多 Runtime 省略归属 → 400 CHANNEL_RUNTIME_REQUIRED',
           r.status_code == 400 and d['code'] == 'CHANNEL_RUNTIME_REQUIRED', d)

    r = mk_channel('r3-显式归属B', 'bot-r3-3', {'runtime_id': rt_b})
    ch_b = r.json().get('data', {}) if r.status_code == 201 else {}
    ok_create = r.status_code == 201 and ch_b.get('runtime_id') == rt_b
    r2 = c.get(f"/channels/{ch_b.get('id')}") if ok_create else None
    ok_read = r2 is not None and r2.status_code == 200 and r2.json()['data']['runtime_id'] == rt_b
    record('B6', '显式归属 B 创建 201 + 读回 runtime_id 一致', ok_create and ok_read,
           {'create_status': r.status_code, 'read_status': r2.status_code if r2 else None,
            'runtime_id': ch_b.get('runtime_id')})

    r = mk_channel('r3-坏归属', 'bot-r3-4', {'runtime_id': 'rt-nonexistent'})
    d = err_detail(r)
    record('B7', '未知 runtime_id → 404 RUNTIME_NOT_FOUND',
           r.status_code == 404 and d['code'] == 'RUNTIME_NOT_FOUND', d)

    r = mk_channel('r3-超长归属', 'bot-r3-5', {'runtime_id': 'x' * 65})
    d = err_detail(r)
    record('B8', 'runtime_id 65 字符 → 400 VALIDATION_ERROR（pydantic 层实机映射 400，OpenAPI 静态 422 不符）',
           r.status_code == 400 and d['code'] == 'VALIDATION_ERROR', d)

    r = mk_channel('r3-撞bot', '  bot-r3-3  ', {'runtime_id': rt_a})
    d = err_detail(r)
    record('B9', '同 bot_id（strip 后）→ 409 CHANNEL_BOT_CONFLICT',
           r.status_code == 409 and d['code'] == 'CHANNEL_BOT_CONFLICT', d)

    r = c.patch(f"/channels/{ch_b['id']}", json={'runtime_id': rt_a}, headers=W)
    ok_patch = r.status_code == 200 and r.json()['data']['runtime_id'] == rt_a
    r2 = c.get(f"/channels/{ch_b['id']}")
    record('B10', '编辑改归属 B→A → 200 读回 A', ok_patch and r2.json()['data']['runtime_id'] == rt_a,
           {'patch_status': r.status_code, 'read_runtime_id': r2.json()['data']['runtime_id']})

    r = c.patch(f"/channels/{ch_b['id']}", json={'name': 'r3-显式归属B-改名'}, headers=W)
    record('B11', '编辑未含 runtime_id → 归属保持 A',
           r.status_code == 200 and r.json()['data']['runtime_id'] == rt_a,
           {'status': r.status_code, 'runtime_id': r.json()['data'].get('runtime_id')})

    r = c.patch(f"/channels/{ch_b['id']}", json={'runtime_id': None}, headers=W)
    d = err_detail(r)
    record('B12', '编辑显式 null（多 Runtime）→ 400 CHANNEL_RUNTIME_REQUIRED',
           r.status_code == 400 and d['code'] == 'CHANNEL_RUNTIME_REQUIRED', d)

    r = c.patch(f"/channels/{ch_b['id']}", json={'runtime_id': 'rt-nonexistent'}, headers=W)
    d = err_detail(r)
    record('B13', '编辑未知 runtime_id → 404 RUNTIME_NOT_FOUND',
           r.status_code == 404 and d['code'] == 'RUNTIME_NOT_FOUND', d)

    # ---------- C. settings 校验（降级不回归） ----------
    r = mk_channel('r3-未知键', 'bot-r3-6', {'runtime_id': rt_a}, {'allow_from': ['old']})
    d = err_detail(r)
    record('C1', '未知 settings 键 → 400 INVALID_CHANNEL_SETTING 文案逐字',
           r.status_code == 400 and d['code'] == 'INVALID_CHANNEL_SETTING' and d['message'] == "未知设置: ['allow_from']", d)

    r = mk_channel('r3-http端点', 'bot-r3-7', {'runtime_id': rt_a}, {'long_connection_url': 'http://openws.work.weixin.qq.com'})
    d = err_detail(r)
    record('C2', 'long_connection_url http → 400 INVALID_URL 首段为字段键名（MINOR-02）',
           r.status_code == 400 and d['code'] == 'INVALID_URL' and d['message'].startswith('long_connection_url'), d)

    r = mk_channel('r3-ftp出站', 'bot-r3-8', {'runtime_id': rt_a}, {'outbound_url': 'ftp://example.com/hook'})
    d = err_detail(r)
    record('C3', 'outbound_url ftp → 400 INVALID_URL 首段为字段键名',
           r.status_code == 400 and d['code'] == 'INVALID_URL' and d['message'].startswith('outbound_url'), d)

    r = mk_channel('r3-reconnect31', 'bot-r3-9', {'runtime_id': rt_a}, {'reconnect_max_seconds': 31})
    d31 = err_detail(r)
    r = mk_channel('r3-reconnect0', 'bot-r3-10', {'runtime_id': rt_a}, {'reconnect_max_seconds': 0})
    d0 = err_detail(r)
    record('C4', 'reconnect_max_seconds 31/0 → 400（范围 1~30）',
           d31['status'] == 400 and d0['status'] == 400, {'v31': d31, 'v0': d0})

    r = mk_channel('r3-reconnect30', 'bot-r3-11', {'runtime_id': rt_a}, {'reconnect_max_seconds': 30})
    ch_c4 = r.json().get('data', {}) if r.status_code == 201 else {}
    record('C5', 'reconnect_max_seconds=30 上界 → 201', r.status_code == 201,
           {'status': r.status_code, 'value': ch_c4.get('settings', {}).get('reconnect_max_seconds')})

    # ---------- D. 上限 16（MAJOR-03） ----------
    r = c.get('/channels', params={'page': 1, 'page_size': 100})
    count = len(items(r))
    fill = 0
    while count + fill < 16:
        i = count + fill
        rr = c.post('/channels', json={'name': f'r3-填充-{i}', 'channel_type': 'cli',
                                       'settings': {}, 'runtime_id': rt_a}, headers=W)
        assert rr.status_code == 201, f'fill {i} failed: {err_detail(rr)}'
        fill += 1
    r = c.get('/channels', params={'page': 1, 'page_size': 100})
    n16 = len(items(r))
    r = mk_channel('r3-第17条', 'bot-r3-17', {'runtime_id': rt_a})
    d = err_detail(r)
    r2 = c.get('/channels', params={'page': 1, 'page_size': 100})
    n_after = len(items(r2))
    record('D1', '16 条时第 17 条 → 400 CHANNEL_LIMIT_EXCEEDED 且未落库',
           n16 == 16 and r.status_code == 400 and d['code'] == 'CHANNEL_LIMIT_EXCEEDED' and n_after == 16,
           {'before': n16, 'attempt': d, 'after': n_after})

    # ---------- E. effective 按归属过滤（DEF-008 / MAJOR-02） ----------
    r = c.get('/channels', params={'page': 1, 'page_size': 100})
    all_ch = items(r)
    expect_a = sorted(x['id'] for x in all_ch if x.get('runtime_id') == rt_a or x.get('runtime_id') is None)
    expect_b = sorted(x['id'] for x in all_ch if x.get('runtime_id') == rt_b)
    r = c.get(f'/runtimes/{rt_a}/config:effective')
    eff_a = r.json()['data']
    got_a = sorted(x['id'] for x in eff_a['body'].get('channels', []))
    record('E1', 'Runtime A effective channels = A 归属 + 历史 NULL 兜底（最早创建 A）',
           r.status_code == 200 and got_a == expect_a,
           {'status': r.status_code, 'expect_n': len(expect_a), 'got_n': len(got_a), 'match': got_a == expect_a})
    r = c.get(f'/runtimes/{rt_b}/config:effective')
    eff_b = r.json()['data']
    got_b = sorted(x['id'] for x in eff_b['body'].get('channels', []))
    record('E2', 'Runtime B effective channels 仅 B 归属（无则不含 channels 键）',
           r.status_code == 200 and got_b == expect_b and (expect_b or 'channels' not in eff_b['body']),
           {'status': r.status_code, 'expect_n': len(expect_b), 'got_n': len(got_b),
            'has_channels_key': 'channels' in eff_b['body']})
    # effective 条目形态：资源表形态（id/channel_type/enabled），非模板 {ref} 残留
    sample = eff_a['body'].get('channels', [{}])[0]
    record('E3', 'effective 通道条目为资源表形态（id/channel_type/enabled/settings）',
           all(k in sample for k in ('id', 'channel_type', 'enabled', 'settings')),
           {'keys': sorted(sample.keys())})

passed = sum(1 for x in results if x['pass'])
summary = {'task': 't_ac432fa3', 'base': BASE, 'total': len(results), 'passed': passed,
           'failed': len(results) - passed, 'cases': results}
out = os.path.join(HERE, 'probe_channel_contract_r3.json')
with open(out, 'w') as f:
    json.dump(summary, f, ensure_ascii=False, indent=1)
print(f'\nRESULT: {passed}/{len(results)} PASS → {out}')
sys.exit(0 if passed == len(results) else 1)