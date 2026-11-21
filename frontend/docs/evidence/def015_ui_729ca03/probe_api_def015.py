"""DEF-015 写审批 UI 卡（t_0e016c61）真实后端 API 全路径探针。

真实 Console API（真库迁移+真登录/CSRF）× 真实 Runtime（_channel_command→ChannelManager
→WeComChannel→ApprovalStore 落盘）。覆盖：401/403 权限与文案/CSRF/列表信封与 wire 字段集/
五态派生与过滤/分页/Query·Body 校验 400/批准·拒绝·重放·终态翻转/404 不越权/
runtime_id 归属 409/离线 503/MAJOR-01 failed→重试/no_runner 503/审计/落盘对账。
"""
from __future__ import annotations

import json
from pathlib import Path

from assemble import HERE, ORIGIN, assemble

RESULT: dict = {'checks': [], 'runner_calls': []}


def check(name: str, ok: bool, detail) -> None:
    RESULT['checks'].append({'check': name, 'ok': bool(ok), 'detail': detail})
    print(('PASS ' if ok else 'FAIL ') + name + ' :: ' + json.dumps(detail, ensure_ascii=False)[:300])


def err_code(body: dict) -> str:
    return (body.get('error') or {}).get('code', '')


def main() -> int:
    from fastapi.testclient import TestClient
    from assemble import load_creds

    env = assemble(db_name='console_probe.db')
    app, ids, fail_id, norun_id = env.app, env.ids, env.fail_id, env.norun_id
    creds = env.creds
    base = '/api/v1/channels'

    def login(client, username, password):
        r = client.post('/api/v1/auth/login', json={'username': username, 'password': password},
                        headers={'Origin': ORIGIN})
        assert r.status_code == 200, r.text
        return {'X-CSRF-Token': r.json()['data']['csrf_token'], 'Origin': ORIGIN}

    admin_c = TestClient(app, base_url='http://testserver')
    viewer_c = TestClient(app, base_url='http://testserver')
    tester_c = TestClient(app, base_url='http://testserver')
    anon_c = TestClient(app, base_url='http://testserver')
    admin = login(admin_c, 'admin', creds['admin_password'])
    viewer = login(viewer_c, 'viewer', creds['viewer_password'])
    tester = login(tester_c, 'tester', creds['tester_password'])

    # ---- 认证 / 权限 / CSRF -------------------------------------------------
    r = anon_c.get(f'{base}/ch-def015/approvals')
    check('未认证 GET approvals → 401', r.status_code == 401, {'http': r.status_code})

    r = viewer_c.get(f'{base}/ch-def015/approvals', headers=viewer)
    body = r.json()
    items = body.get('items', [])
    check('viewer(channels:read) 可见 5 条 pending', r.status_code == 200 and body.get('total') == 5
          and {i['status'] for i in items} == {'pending'},
          {'http': r.status_code, 'total': body.get('total')})
    check('平铺分页信封 wire keys', set(body.keys()) == {'items', 'total', 'page', 'page_size', 'request_id'},
          {'keys': sorted(body.keys())})
    wire_keys = {'id', 'status', 'executed', 'user_id', 'chat_id', 'chat_type', 'text', 'msg_id',
                 'session_key', 'created_at', 'decided_at', 'decided_by', 'result'}
    check('wire 字段集 == approval_payload（不暴露 claimed/failed_error/channel_id）',
          all(set(i.keys()) == wire_keys for i in items),
          {'sample_keys': sorted(items[0].keys()) if items else []})
    check('列表 reverse（最新在前，镜像 _approval_items）',
          [i['id'] for i in items] == list(reversed(ids)), {'order': [i['id'] for i in items]})
    check('列表含 user_id/chat_id/text/created_at（单聊 chat_id 为空串是真实行为）', all(
        i.get('user_id') == 'ZhuJun' and i.get('chat_id') is not None and i.get('text') and i.get('created_at')
        for i in items), {'sample': {k: items[0].get(k) for k in ('user_id', 'chat_id', 'chat_type', 'text', 'created_at')} if items else {}})

    r = tester_c.get(f'{base}/ch-def015/approvals', headers=tester)
    check('tester 无 channels:read → 403 文案逐字', r.status_code == 403
          and err_code(r.json()) == 'FORBIDDEN'
          and r.json()['error']['message'] == '缺少权限: channels:read',
          {'http': r.status_code, 'body': r.json()})

    r = viewer_c.post(f'{base}/ch-def015/approve', headers=viewer,
                      json={'approval_id': ids[0], 'approved': True})
    check('viewer 决策 → 403 全局范围文案逐字', r.status_code == 403
          and r.json()['error']['message'] == '需要全局范围权限: channels:write',
          {'http': r.status_code, 'body': r.json()})

    r = admin_c.post(f'{base}/ch-def015/approve', headers={'Origin': ORIGIN},
                     json={'approval_id': ids[0], 'approved': True})
    check('admin 无 CSRF → 403', r.status_code == 403, {'http': r.status_code, 'code': err_code(r.json())})
    check('CSRF 拦截后未执行', len(env.runner_calls) == 1, {'runner_calls': len(env.runner_calls)})

    # ---- 批准 / 重放 / 终态 -------------------------------------------------
    before = len(env.runner_calls)
    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': ids[0], 'approved': True, 'decided_by': '冒名者'})
    data = r.json().get('data') or {}
    check('批准 pending → 200 executed + 文案', r.status_code == 200 and data.get('status') == 'executed'
          and data.get('executed') is True and data.get('message') == '审批通过，任务已执行（只执行一次）',
          {'http': r.status_code, 'status': data.get('status'), 'msg': data.get('message')})
    check('批准只执行一次（runner +1）', len(env.runner_calls) == before + 1,
          {'delta': len(env.runner_calls) - before})
    check('decided_by 取登录用户名（防冒名）', (data.get('approval') or {}).get('decided_by') == 'admin',
          {'decided_by': (data.get('approval') or {}).get('decided_by')})
    check('批准返回 delivery（真实发送路径）', isinstance(data.get('delivery'), dict),
          {'delivery_ok': (data.get('delivery') or {}).get('ok')})

    r = viewer_c.get(f'{base}/ch-def015/approvals', headers=viewer)
    st = {i['id']: i['status'] for i in r.json()['items']}
    check('列表派生 executed 优先于存储 approved', st.get(ids[0]) == 'executed', st)

    before = len(env.runner_calls)
    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': ids[0], 'approved': True})
    data = r.json().get('data') or {}
    check('重复批准 → 200 already_executed 幂等不重放执行', r.status_code == 200
          and data.get('status') == 'already_executed' and len(env.runner_calls) == before
          and data.get('message') == '该审批此前已执行，本次未重复执行',
          {'http': r.status_code, 'status': data.get('status'), 'delta': len(env.runner_calls) - before})

    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': ids[0], 'approved': False})
    check('已执行项再拒绝 → 409 ALREADY_DECIDED', r.status_code == 409
          and err_code(r.json()) == 'ALREADY_DECIDED', {'http': r.status_code, 'body': r.json()})

    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': ids[1], 'approved': False})
    data = r.json().get('data') or {}
    check('拒绝 pending → 200 rejected 无执行', r.status_code == 200 and data.get('status') == 'rejected'
          and data.get('executed') is False and data.get('message') == '已拒绝该写任务，未执行业务写',
          {'http': r.status_code, 'status': data.get('status')})
    before = len(env.runner_calls)
    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': ids[1], 'approved': True})
    check('拒绝后批准 → 409 终态不可翻转', r.status_code == 409
          and err_code(r.json()) == 'ALREADY_DECIDED' and len(env.runner_calls) == before,
          {'http': r.status_code})

    # ---- 404 / 不越权 -------------------------------------------------------
    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': 'no-such-approval', 'approved': True})
    check('未知 approval_id → 404 APPROVAL_NOT_FOUND', r.status_code == 404
          and err_code(r.json()) == 'APPROVAL_NOT_FOUND', {'http': r.status_code})
    r = admin_c.post(f'{base}/no-such-channel/approve', headers=admin,
                     json={'approval_id': ids[2], 'approved': True})
    check('未知 channel → 404 CHANNEL_NOT_FOUND', r.status_code == 404
          and err_code(r.json()) == 'CHANNEL_NOT_FOUND', {'http': r.status_code})
    r = admin_c.post(f'{base}/ch-free/approve', headers=admin,
                     json={'approval_id': ids[2], 'approved': True})
    check('跨通道审批 id → 404 不越权', r.status_code == 404, {'http': r.status_code})
    r = viewer_c.get(f'{base}/ch-free/approvals', headers=viewer)
    check('免审批通道列表为空（行为不变）', r.status_code == 200 and r.json()['total'] == 0,
          {'http': r.status_code, 'total': r.json().get('total')})

    # ---- 过滤 / 分页 / 校验 -------------------------------------------------
    r = viewer_c.get(f'{base}/ch-def015/approvals?status=pending', headers=viewer)
    d = r.json()
    check('status=pending 过滤（5-2=3）', r.status_code == 200 and d['total'] == 3
          and {i['id'] for i in d['items']} == set(ids[2:]), {'total': d.get('total')})
    for st, n in (('executed', 1), ('rejected', 1)):
        r = viewer_c.get(f'{base}/ch-def015/approvals?status={st}', headers=viewer)
        check(f'status={st} 过滤', r.json()['total'] == n, {'total': r.json().get('total')})
    r = viewer_c.get(f'{base}/ch-def015/approvals?page=1&page_size=2', headers=viewer)
    d = r.json()
    check('分页 page_size=2 / total=5', d['total'] == 5 and len(d['items']) == 2 and d['page_size'] == 2,
          {'total': d.get('total'), 'len': len(d.get('items', []))})
    r = viewer_c.get(f'{base}/ch-def015/approvals?page=3&page_size=2', headers=viewer)
    check('分页尾页 page=3 余 1 条', len(r.json()['items']) == 1, {'len': len(r.json().get('items', []))})
    r = viewer_c.get(f'{base}/ch-def015/approvals', headers=viewer)
    check('page_size 默认 50', r.json()['page_size'] == 50, {'page_size': r.json().get('page_size')})

    r = viewer_c.get(f'{base}/ch-def015/approvals?status=bogus', headers=viewer)
    check('非法 status → 400', r.status_code == 400, {'http': r.status_code, 'code': err_code(r.json())})
    for q in ('page=0', 'page_size=0', 'page_size=101'):
        r = viewer_c.get(f'{base}/ch-def015/approvals?{q}', headers=viewer)
        check(f'Query 越界 {q} → 400', r.status_code == 400, {'http': r.status_code})

    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': '   ', 'approved': True})
    check('空白 approval_id → 400（MINOR-04 不下发 Runtime）', r.status_code == 400,
          {'http': r.status_code, 'body': r.json()})
    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': ' x ' * 30, 'approved': True})
    check('approval_id >64 → 400', r.status_code == 400, {'http': r.status_code})
    for body in ({'approval_id': ids[2], 'approved': 'banana'},
                 {'approval_id': ids[2], 'approved': True, 'timeout_seconds': 0},
                 {'approval_id': ids[2], 'approved': True, 'timeout_seconds': 601},
                 {'approved': True}):
        r = admin_c.post(f'{base}/ch-def015/approve', headers=admin, json=body)
        check(f'Body 校验 {sorted(body.keys())} → 400', r.status_code == 400, {'http': r.status_code})
    r = admin_c.post(f'{base}/ch-def015/approve', headers=admin,
                     json={'approval_id': f'  {ids[3]}  ', 'approved': True})
    check('approval_id strip 后正常决策（MINOR-04）', r.status_code == 200
          and (r.json().get('data') or {}).get('status') == 'executed',
          {'http': r.status_code, 'status': (r.json().get('data') or {}).get('status')})

    # ---- runtime_id 归属 / 离线 ---------------------------------------------
    r = viewer_c.get(f'{base}/ch-def015/approvals?runtime_id=rt-offline', headers=viewer)
    check('runtime_id 与归属不一致 → 409 CHANNEL_RUNTIME_MISMATCH', r.status_code == 409
          and err_code(r.json()) == 'CHANNEL_RUNTIME_MISMATCH', {'http': r.status_code, 'body': r.json()})
    r = viewer_c.get(f'{base}/ch-def015/approvals?runtime_id=rt-def015', headers=viewer)
    check('显式指定归属 runtime → 200', r.status_code == 200, {'http': r.status_code})
    r = viewer_c.get(f'{base}/ch-def015/approvals?runtime_id=rt-nope', headers=viewer)
    check('未知 runtime → 404 RUNTIME_NOT_FOUND', r.status_code == 404
          and err_code(r.json()) == 'RUNTIME_NOT_FOUND', {'http': r.status_code})
    r = viewer_c.get(f'{base}/ch-offline/approvals', headers=viewer)
    check('离线通道 GET → 503 CHANNEL_RUNTIME_OFFLINE', r.status_code == 503
          and err_code(r.json()) == 'CHANNEL_RUNTIME_OFFLINE', {'http': r.status_code, 'body': r.json()})
    r = admin_c.post(f'{base}/ch-offline/approve', headers=admin,
                     json={'approval_id': ids[3], 'approved': True})
    check('离线通道 POST → 503 未执行', r.status_code == 503, {'http': r.status_code})

    # ---- MAJOR-01：failed → 重试 --------------------------------------------
    r = viewer_c.get(f'{base}/ch-fail/approvals', headers=viewer)
    check('ch-fail 初始 1 条 pending', r.json()['total'] == 1
          and r.json()['items'][0]['status'] == 'pending', {'total': r.json().get('total')})
    before = len(env.runner_calls)
    r = admin_c.post(f'{base}/ch-fail/approve', headers=admin,
                     json={'approval_id': fail_id, 'approved': True})
    check('runner 抛错 → 502 COMMAND_REJECTED（NACK 保留）', r.status_code == 502
          and err_code(r.json()) == 'COMMAND_REJECTED', {'http': r.status_code, 'body': r.json()})
    check('失败尝试计入 runner 调用', len(env.runner_calls) == before + 1,
          {'delta': len(env.runner_calls) - before})
    r = viewer_c.get(f'{base}/ch-fail/approvals', headers=viewer)
    it = r.json()['items'][0]
    check('失败后派生状态 failed（列表可见，MAJOR-01）', it['status'] == 'failed' and it['executed'] is False,
          {'status': it['status'], 'executed': it['executed']})
    check('failed 不暴露 failed_error/claimed', 'failed_error' not in it and 'claimed' not in it,
          {'keys': sorted(it.keys())})
    r = viewer_c.get(f'{base}/ch-fail/approvals?status=failed', headers=viewer)
    check('status=failed 过滤命中', r.json()['total'] == 1, {'total': r.json().get('total')})
    env.fail_flag['fail'] = False
    r = admin_c.post(f'{base}/ch-fail/approve', headers=admin,
                     json={'approval_id': fail_id, 'approved': True})
    data = r.json().get('data') or {}
    check('failed 项再次批准 → 200 executed（重试不卡 in_progress）', r.status_code == 200
          and data.get('status') == 'executed', {'http': r.status_code, 'status': data.get('status')})
    r = viewer_c.get(f'{base}/ch-fail/approvals', headers=viewer)
    check('重试成功后派生 executed 覆盖 failed', r.json()['items'][0]['status'] == 'executed',
          {'status': r.json()['items'][0]['status']})
    r = admin_c.post(f'{base}/ch-fail/approve', headers=admin,
                     json={'approval_id': fail_id, 'approved': False})
    check('failed→executed 后拒绝 → 409（终态）', r.status_code == 409, {'http': r.status_code})

    # ---- no_runner → 503 APPROVAL_RUNNER_UNAVAILABLE -------------------------
    r = admin_c.post(f'{base}/ch-norun/approve', headers=admin,
                     json={'approval_id': norun_id, 'approved': True})
    check('runner 不可用 → 503 APPROVAL_RUNNER_UNAVAILABLE', r.status_code == 503
          and err_code(r.json()) == 'APPROVAL_RUNNER_UNAVAILABLE', {'http': r.status_code, 'body': r.json()})
    r = viewer_c.get(f'{base}/ch-norun/approvals', headers=viewer)
    check('no_runner 失败后同样 failed 可重试（claim 已释放）',
          r.json()['items'][0]['status'] == 'failed', {'status': r.json()['items'][0]['status']})

    # ---- 审计 / 落盘对账 -----------------------------------------------------
    from console.db.models import AuditEvent
    with app.state.session_factory() as session:
        rows = session.query(AuditEvent).filter(AuditEvent.action == 'channel.approve').all()
        outcomes = sorted({row.outcome for row in rows})
        bad = [row.detail_json for row in rows
               if not (json.loads(row.detail_json or '{}').get('approval_id')
                       and json.loads(row.detail_json or '{}').get('channel_id'))]
    check('决策审计 channel.approve 成功/失败均留痕且含 channel_id/approval_id',
          len(rows) >= 10 and outcomes == ['failure', 'success'] and not bad,
          {'count': len(rows), 'outcomes': outcomes, 'bad': len(bad)})

    final = env.mgr.approvals('wecom-def015')
    statuses = {i['id']: (i['status'], i['executed'], i['decided_by']) for i in final['items']}
    check('runtime 终态对账：executed×2 / rejected×1 / pending×2，决策人=admin',
          statuses[ids[0]][:2] == ('executed', True) and statuses[ids[1]][:2] == ('rejected', False)
          and statuses[ids[2]][:2] == ('pending', False)
          and statuses[ids[3]][:2] == ('executed', True) and statuses[ids[4]][:2] == ('pending', False)
          and statuses[ids[0]][2] == 'admin', statuses)
    disk = json.loads((env.state / 'channels-wecom-def015' / 'wecom_approvals.json').read_text())
    check('审批落盘与内存一致（重启可恢复）',
          disk['items'][ids[0]]['executed'] is True and disk['items'][ids[1]]['status'] == 'rejected',
          {k: (v['status'], v['executed']) for k, v in disk['items'].items()})
    check('runner 总执行次数对账（free 1 + 批准 2 + 失败尝试 1 + 重试 1 = 5）',
          len(env.runner_calls) == 5, {'calls': len(env.runner_calls)})

    RESULT['runner_calls'] = env.runner_calls
    out = HERE / 'probe_result.json'
    out.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2))
    failed = [c for c in RESULT['checks'] if not c['ok']]
    print(f"\nTOTAL={len(RESULT['checks'])} FAILED={len(failed)}")
    for c in failed:
        print('FAILED:', c['check'])
    return 0 if not failed else 1


if __name__ == '__main__':
    raise SystemExit(main())
