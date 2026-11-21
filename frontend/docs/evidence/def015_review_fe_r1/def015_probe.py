"""独立复审探针（frontend_reviewer / t_83fa8e4b）：真实 Console API over HTTP
（uvicorn 真实端口 + 真 SQLite 迁移 + 真登录/CSRF）× 真实 Runtime
（runtime.service CHANNEL_COMMAND → ChannelManager → WeComChannel → ApprovalStore 落盘）。

只读/低频探测：不改动仓库，状态目录在 scratch 下，用后清理。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path('/opt/data/projects/flash-agent/backend/flash-agent-backend')
sys.path.insert(0, str(BACKEND))

BASE = Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015')
PORT = 18015
ORIGIN = f'http://127.0.0.1:{PORT}'
CHECKS: list[dict] = []

ADMIN_PW = 'ProbeAdmin-' + uuid.uuid4().hex[:10]
VIEWER_PW = 'ProbeViewer-' + uuid.uuid4().hex[:10]
TESTER_PW = 'ProbeTester-' + uuid.uuid4().hex[:10]
SCOPE_PW = 'ProbeScope-' + uuid.uuid4().hex[:10]


def check(name: str, ok: bool, detail) -> None:
    CHECKS.append({'check': name, 'ok': bool(ok), 'detail': detail})
    print(('PASS ' if ok else 'FAIL ') + name + ' :: ' + json.dumps(detail, ensure_ascii=False)[:400])


def build_runtime():
    from runtime.service import create_app as create_runtime_app
    from runtime.channels.manager import ChannelRuntime
    from runtime.channels.wecom import InboundMessage, WeComChannel, WeComConfig

    state = BASE / 'rt'
    stub = SimpleNamespace(config=SimpleNamespace(capabilities=['flash']),
                           runtime_id='rt-main', store=None)
    create_runtime_app(client=stub, state_dir=str(state), enable_channels=True)
    handler = stub.channel_command_handler
    mgr = stub.channel_manager
    runner_calls: list[dict] = []
    fail_flag = {'fail': True}

    def make(name: str, approval: bool = True, *, fail: bool = False, no_runner: bool = False):
        settings = {
            'bot_id': f'bot-{name}', 'allowed_users': ['ZhuJun'], 'allowed_groups': [],
            'require_mention': False, 'ack_message': '已收到，正在处理',
            'max_segment_chars': 200, 'write_approval_required': approval,
            'dedupe_ttl_seconds': 300,
        }
        cfg = WeComConfig.from_settings(settings, runtime_id='rt-main', name=name)

        def runner(session_key: str, text: str) -> str:
            runner_calls.append({'channel': name, 'text': text})
            if fail and fail_flag['fail']:
                raise RuntimeError('probe runner boom')
            return f'任务已创建：{text}'

        ch = WeComChannel(cfg, state_dir=str(state / f'ch-{name}'),
                          runner=None if no_runner else runner)
        mgr.channels[name] = ChannelRuntime(config=cfg, fingerprint=name, channel=ch,
                                            status='connected')
        return ch

    ch_main = make('ch-main')
    ch_fail = make('ch-fail', fail=True)
    ch_norun = make('ch-norun', no_runner=True)
    ch_free = make('ch-free', approval=False)

    async def seed():
        ids = []
        for i, (text, ctype, chat) in enumerate([
            ('新建一个测试任务：PROBE-A 报销汇总', 'single', ''),
            ('删除任务 PROBE-B', 'single', ''),
            ('修改任务 PROBE-C 的说明', 'group', 'probe-group-1'),
            ('新建一个测试任务：PROBE-D 发票明细', 'group', 'probe-group-1'),
            ('提交任务 PROBE-E 的截止时间', 'single', ''),
        ]):
            r = await ch_main.handle(InboundMessage(
                msg_id=f'pm-{i}', user_id='ZhuJun', chat_type=ctype, chat_id=chat,
                text=text))
            assert r.status == 'approval_required' and r.approval_id, r
            ids.append(r.approval_id)
        f = await ch_fail.handle(InboundMessage(msg_id='pm-fail', user_id='ZhuJun',
                                                chat_type='single', text='新建任务 PROBE-FAIL'))
        n = await ch_norun.handle(InboundMessage(msg_id='pm-norun', user_id='ZhuJun',
                                                 chat_type='single', text='新建任务 PROBE-NORUN'))
        free = await ch_free.handle(InboundMessage(msg_id='pm-free', user_id='ZhuJun',
                                                   chat_type='single', text='新建任务 PROBE-FREE'))
        return ids, f, n, free

    ids, f, n, free = asyncio.run(seed())
    assert free.status == 'replied', free
    assert f.status == 'approval_required', f
    return SimpleNamespace(handler=handler, mgr=mgr, ids=ids, fail_id=f.approval_id,
                           norun_id=n.approval_id, runner_calls=runner_calls,
                           fail_flag=fail_flag, state=state)


def build_console():
    from tests.conftest import upgrade
    from console.config import Settings
    from console.main import create_app

    db_path = BASE / 'console_probe.db'
    upgrade(f'sqlite:///{db_path}', 'head')
    settings = Settings(
        env='test', database_url=f'sqlite:///{db_path}', backup_dir=str(BASE / 'backups'),
        session_secret='probe-' + uuid.uuid4().hex, session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=f'{ORIGIN},http://localhost:5173',
        login_rate_limit_window=300, login_rate_limit_max=100,
        bootstrap_admin_username='admin', bootstrap_admin_password=ADMIN_PW,
        db_fs_guard_enabled=False, control_enabled=False,
    )
    return create_app(settings), db_path


def wire(app, rt):
    class Hub:
        def __init__(self):
            self.calls = []

        def is_online(self, device_type, device_id):
            return device_type == 'runtime' and device_id == 'rt-main'

        async def send_command(self, device_type, device_id, type_, payload, *,
                               correlation_id=None, ttl_seconds=None):
            self.calls.append({'type': type_, 'payload': dict(payload)})
            try:
                result = rt.handler(payload['action'], payload)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:  # noqa: BLE001
                return SimpleNamespace(payload={'ok': False, 'result': {},
                                                'error_code': 'COMMAND_REJECTED',
                                                'message': f'通道命令执行失败: {type(exc).__name__}'})
            ok = bool(result.get('ok', True))
            return SimpleNamespace(payload={
                'ok': ok, 'result': result,
                'error_code': result.get('error_code') or ('OK' if ok else 'COMMAND_REJECTED'),
                'message': result.get('message') or '',
            })

    hub = Hub()
    app.state.hub = hub
    return hub


def seed_db(app):
    from console.db.bootstrap import bootstrap
    from console.db.models import Channel, Role, Runtime, User, UserRole
    from console.security.passwords import hash_password
    from sqlalchemy import select

    now = '2026-11-21T00:00:00Z'
    with app.state.session_factory() as session:
        bootstrap(session, admin_username='admin', admin_password=ADMIN_PW)
        session.commit()
        users = [
            ('viewer', 'viewer', VIEWER_PW, 'global', ''),
            ('tester', 'tester', TESTER_PW, 'global', ''),
            # 关键：system_admin 角色但 runtime 作用域（有 channels:write 码但非全局）
            ('scopeadmin', 'system_admin', SCOPE_PW, 'runtime', 'rt-main'),
        ]
        for username, role_code, password, scope, scope_id in users:
            role = session.scalar(select(Role).where(Role.code == role_code))
            session.add(User(id=f'{username}-1', username=username, display_name=username,
                             password_hash=hash_password(password), status='active',
                             created_at=now, updated_at=now))
            session.flush()
            session.add(UserRole(user_id=f'{username}-1', role_id=role.id,
                                 scope_type=scope, scope_id=scope_id))
        session.add(Runtime(id='rt-main', name='rt-main', status='online',
                            runtime_version='0.1.0', protocol_version='1.0',
                            capabilities_json=json.dumps(['fast_runner', 'channels']),
                            created_at=now, updated_at=now))
        session.add(Runtime(id='rt-offline', name='rt-offline', status='offline',
                            runtime_version='0.1.0', protocol_version='1.0',
                            capabilities_json=json.dumps(['channels']),
                            created_at=now, updated_at=now))
        session.commit()
        for cid, name, rt_id in (
            ('ch-main', 'ch-main', 'rt-main'),
            ('ch-fail', 'ch-fail', 'rt-main'),
            ('ch-norun', 'ch-norun', 'rt-main'),
            ('ch-free', 'ch-free', 'rt-main'),
            ('ch-offline', 'ch-offline', 'rt-offline'),
        ):
            session.add(Channel(id=cid, name=name, channel_type='wecom', runtime_id=rt_id,
                                settings_json=json.dumps({'bot_id': f'bot-{name}'}),
                                created_at=now, updated_at=now))
        session.commit()


def serve(app):
    import uvicorn
    cfg = uvicorn.Config(app, host='127.0.0.1', port=PORT, log_level='error',
                         access_log=False, lifespan='on')
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    import requests
    for _ in range(100):
        try:
            r = requests.get(f'{ORIGIN}/ready', timeout=2)
            if r.status_code < 500:
                return server, t
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    raise RuntimeError('uvicorn not ready')


def main() -> int:
    import requests

    if BASE.exists():
        shutil.rmtree(BASE)
    BASE.mkdir(parents=True, exist_ok=True)
    (BASE / 'backups').mkdir(exist_ok=True)

    rt = build_runtime()
    app, _db = build_console()
    hub = wire(app, rt)
    seed_db(app)
    server, _thread = serve(app)

    def login(username, password):
        s = requests.Session()
        r = s.post(f'{ORIGIN}/api/v1/auth/login',
                   json={'username': username, 'password': password},
                   headers={'Origin': ORIGIN}, timeout=10)
        assert r.status_code == 200, (username, r.status_code, r.text)
        data = r.json()['data']
        return s, {'X-CSRF-Token': data['csrf_token'], 'Origin': ORIGIN}, data['user']

    admin, ah, admin_me = login('admin', ADMIN_PW)
    viewer, vh, viewer_me = login('viewer', VIEWER_PW)
    tester, th, tester_me = login('tester', TESTER_PW)
    scope, sh, scope_me = login('scopeadmin', SCOPE_PW)

    api = f'{ORIGIN}/api/v1'
    ids = rt.ids
    base = f'{api}/channels'

    def err(body):
        return (body.get('error') or {}).get('code', '')

    # ---------- 认证 / 权限 ----------
    anon = requests.get(f'{base}/ch-main/approvals', timeout=10)
    check('未认证 GET approvals → 401', anon.status_code == 401, {'http': anon.status_code})

    r = viewer.get(f'{base}/ch-main/approvals', headers=vh, timeout=10)
    body = r.json()
    items = body.get('items', [])
    check('viewer(channels:read) GET 200 + 5 条 pending', r.status_code == 200 and body.get('total') == 5
          and len(items) == 5, {'http': r.status_code, 'total': body.get('total')})

    wire_keys = {'id', 'status', 'executed', 'user_id', 'chat_type', 'chat_id', 'msg_id', 'text',
                 'session_key', 'created_at', 'decided_at', 'decided_by', 'result'}
    check('平铺分页信封 keys', set(body.keys()) == {'items', 'total', 'page', 'page_size', 'request_id'},
          {'keys': sorted(body.keys())})
    check('wire 字段集 == approval_payload（无 claimed/failed_error/channel_id）',
          all(set(i.keys()) == wire_keys for i in items),
          {'sample': sorted(items[0].keys()) if items else []})
    check('reverse：最新在前', [i['id'] for i in items] == list(reversed(ids)),
          {'order': [i['id'] for i in items]})
    single = next((i for i in items if i['chat_type'] == 'single'), None)
    group = next((i for i in items if i['chat_type'] == 'group'), None)
    check('单聊 chat_id 为空串（前端需兜底 user_id）', single is not None and single['chat_id'] == '',
          {'single': {k: single.get(k) for k in ('user_id', 'chat_id', 'chat_type')} if single else None})
    check('群聊 chat_id 保留', group is not None and group['chat_id'] == 'probe-group-1',
          {'group': group.get('chat_id') if group else None})

    r = tester.get(f'{base}/ch-main/approvals', headers=th, timeout=10)
    check('tester 无 channels:read → 403 「缺少权限: channels:read」',
          r.status_code == 403 and err(r.json()) == 'FORBIDDEN'
          and r.json()['error']['message'] == '缺少权限: channels:read',
          {'http': r.status_code, 'body': r.json().get('error')})

    # 作用域管理员：channels:write 码但非全局 → GET 200 / POST 403
    r = scope.get(f'{base}/ch-main/approvals', headers=sh, timeout=10)
    check('scopeadmin(runtime 作用域 system_admin) GET 200（channels:read 范围无关）',
          r.status_code == 200, {'http': r.status_code})
    r = scope.post(f'{base}/ch-main/approve', headers=sh, timeout=10,
                   json={'approval_id': ids[0], 'approved': True})
    check('scopeadmin POST → 403 「需要全局范围权限: channels:write」（UI 只读降级依据）',
          r.status_code == 403 and r.json()['error']['message'] == '需要全局范围权限: channels:write',
          {'http': r.status_code, 'body': r.json().get('error')})
    check('scopeadmin 被拒后审批仍 pending（未越权执行）',
          any(i['id'] == ids[0] and i['status'] == 'pending'
              for i in admin.get(f'{base}/ch-main/approvals?status=pending', headers=ah,
                                 timeout=10).json()['items']), {'id': ids[0]})

    # ---------- Query 边界 ----------
    for q, label in [('status=bogus', 'status pattern'), ('page=0', 'page ge=1'),
                     ('page_size=0', 'page_size ge=1'), ('page_size=101', 'page_size le=100'),
                     ('page=abc', 'page int')]:
        r = admin.get(f'{base}/ch-main/approvals?{q}', headers=ah, timeout=10)
        check(f'Query 边界 {label} → 400 VALIDATION_ERROR',
              r.status_code == 400 and err(r.json()) == 'VALIDATION_ERROR',
              {'q': q, 'http': r.status_code, 'code': err(r.json()),
               'fields': (r.json().get('error', {}).get('details') or {}).get('fields')})
    r = admin.get(f'{base}/ch-main/approvals?page_size=100', headers=ah, timeout=10)
    check('page_size=100（契约上限）→ 200', r.status_code == 200, {'http': r.status_code})
    r = admin.get(f'{base}/ch-main/approvals', headers=ah, timeout=10)
    check('默认 page_size=50', r.json().get('page_size') == 50, {'page_size': r.json().get('page_size')})

    # 分页窗口 + 状态过滤
    r = admin.get(f'{base}/ch-main/approvals?page=2&page_size=2', headers=ah, timeout=10)
    body = r.json()
    check('分页窗口 page=2&page_size=2 → 第 3/4 条（先过滤后分页）',
          r.status_code == 200 and len(body['items']) == 2 and body['total'] == 5
          and [i['id'] for i in body['items']] == [items[2]['id'], items[3]['id']],
          {'ids': [i['id'] for i in body['items']]})
    r = admin.get(f'{base}/ch-main/approvals?status=pending', headers=ah, timeout=10)
    check('status=pending 过滤 5 条', r.json()['total'] == 5, {'total': r.json()['total']})
    r = admin.get(f'{base}/ch-main/approvals?status=executed', headers=ah, timeout=10)
    check('status=executed 过滤当前 0 条', r.json()['total'] == 0, {'total': r.json()['total']})

    # 通道 / runtime 解析
    r = admin.get(f'{base}/ch-nope/approvals', headers=ah, timeout=10)
    check('未知通道 → 404 CHANNEL_NOT_FOUND',
          r.status_code == 404 and err(r.json()) == 'CHANNEL_NOT_FOUND',
          {'http': r.status_code, 'code': err(r.json())})
    r = admin.get(f'{base}/ch-main/approvals?runtime_id=rt-nope', headers=ah, timeout=10)
    check('runtime_id 不存在 → 404 RUNTIME_NOT_FOUND',
          r.status_code == 404 and err(r.json()) == 'RUNTIME_NOT_FOUND',
          {'http': r.status_code, 'code': err(r.json())})
    r = admin.get(f'{base}/ch-main/approvals?runtime_id=rt-offline', headers=ah, timeout=10)
    check('runtime_id 与归属不符 → 409 CHANNEL_RUNTIME_MISMATCH',
          r.status_code == 409 and err(r.json()) == 'CHANNEL_RUNTIME_MISMATCH',
          {'http': r.status_code, 'code': err(r.json())})
    r = admin.get(f'{base}/ch-offline/approvals', headers=ah, timeout=10)
    check('离线 Runtime → 503 CHANNEL_RUNTIME_OFFLINE + 文案',
          r.status_code == 503 and err(r.json()) == 'CHANNEL_RUNTIME_OFFLINE'
          and r.json()['error']['message'] == 'Runtime rt-offline 控制连接不可用，无法下发通道命令',
          {'http': r.status_code, 'body': r.json().get('error')})
    r = admin.get(f'{base}/ch-free/approvals', headers=ah, timeout=10)
    check('write_approval_required=false → 200 空列表（行为不变）',
          r.status_code == 200 and r.json()['total'] == 0, {'body': r.json().get('total')})

    # ---------- 决策：批准 / 重放 ----------
    used = [c for c in rt.runner_calls if c['channel'] == 'ch-main']
    before_calls = len(used)
    target = items[-1]['id']  # 最早一条（真正 pending，single 聊天）
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': target, 'approved': True, 'decided_by': 'impostor'})
    body = r.json().get('data') or {}
    check('批准 pending → 200 executed（信封 data/request_id）',
          r.status_code == 200 and body.get('status') == 'executed' and body.get('executed') is True,
          {'http': r.status_code, 'status': body.get('status'), 'keys': sorted(r.json().keys())})
    check('decided_by 取登录用户名（body impostor 不采信）',
          (body.get('approval') or {}).get('decided_by') == 'admin',
          {'decided_by': (body.get('approval') or {}).get('decided_by')})
    check('message 文案 == 后端 _APPROVE_MESSAGES',
          body.get('message') == '审批通过，任务已执行（只执行一次）', {'message': body.get('message')})
    after_calls = len([c for c in rt.runner_calls if c['channel'] == 'ch-main'])
    check('runner 恰好执行一次', after_calls == before_calls + 1,
          {'before': before_calls, 'after': after_calls})
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': target, 'approved': True})
    body2 = r.json().get('data') or {}
    check('重复批准 → 200 already_executed（不重复执行）',
          r.status_code == 200 and body2.get('status') == 'already_executed'
          and len([c for c in rt.runner_calls if c['channel'] == 'ch-main']) == after_calls,
          {'http': r.status_code, 'status': body2.get('status')})

    # ---------- 拒绝 / 终态不可翻转 ----------
    reject_id = items[-2]['id']
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': reject_id, 'approved': False})
    body = r.json().get('data') or {}
    check('拒绝 pending → 200 rejected + executed=false + result null',
          r.status_code == 200 and body.get('status') == 'rejected'
          and body.get('executed') is False and (body.get('approval') or {}).get('result') is None,
          {'http': r.status_code, 'status': body.get('status')})
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': reject_id, 'approved': False})
    body = r.json()
    check('再拒绝 → 409 ALREADY_DECIDED + details.status',
          r.status_code == 409 and err(body) == 'ALREADY_DECIDED'
          and (body.get('error', {}).get('details') or {}).get('status') == 'already_decided',
          {'http': r.status_code, 'code': err(body),
           'details': body.get('error', {}).get('details')})
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': reject_id, 'approved': True})
    check('已拒绝再批准 → 409 ALREADY_DECIDED（终态不可翻转）',
          r.status_code == 409 and err(r.json()) == 'ALREADY_DECIDED',
          {'http': r.status_code, 'code': err(r.json())})

    # ---------- 404 不越权 / 校验 ----------
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': 'apr-not-exist', 'approved': True})
    check('未知 approval_id → 404 APPROVAL_NOT_FOUND（message=通道命令失败）',
          r.status_code == 404 and err(r.json()) == 'APPROVAL_NOT_FOUND'
          and r.json()['error']['message'] == '通道命令失败',
          {'http': r.status_code, 'body': r.json().get('error')})
    r = admin.post(f'{base}/ch-fail/approve', headers=ah, timeout=20,
                   json={'approval_id': target, 'approved': True})
    check('跨通道 approval_id → 404（不泄漏/不越权）',
          r.status_code == 404 and err(r.json()) == 'APPROVAL_NOT_FOUND',
          {'http': r.status_code, 'code': err(r.json())})

    valid_id = [i for i in admin.get(f'{base}/ch-main/approvals?status=pending', headers=ah,
                                    timeout=10).json()['items']][0]['id']
    cases = [
        ({'approved': True}, 'missing'),
        ({'approval_id': valid_id}, 'missing'),
        ({'approval_id': '', 'approved': True}, 'string_too_short'),
        ({'approval_id': '   ', 'approved': True}, 'value_error'),
        ({'approval_id': 'x' * 65, 'approved': True}, 'string_too_long'),
        ({'approval_id': valid_id, 'approved': 'true'}, 'bool_type'),
        ({'approval_id': valid_id, 'approved': True, 'timeout_seconds': 0}, 'greater_than_equal'),
        ({'approval_id': valid_id, 'approved': True, 'timeout_seconds': 601}, 'less_than_equal'),
    ]
    for payload, ftype in cases:
        r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20, json=payload)
        fields = (r.json().get('error', {}).get('details') or {}).get('fields') or []
        check(f'body 校验 {ftype} → 400 VALIDATION_ERROR',
              r.status_code == 400 and err(r.json()) == 'VALIDATION_ERROR'
              and any(f.get('type') == ftype for f in fields),
              {'http': r.status_code, 'fields': fields})
    r = admin.post(f'{base}/ch-main/approve', headers=ah, timeout=20,
                   json={'approval_id': '  ', 'approved': True})
    msg = [f.get('msg') for f in (r.json().get('error', {}).get('details') or {}).get('fields', [])]
    check('空白 approval_id 文案逐字（mock 镜像同一文案）',
          'Value error, approval_id 不能为空白字符串' in msg, {'msgs': msg})

    # CSRF
    r = admin.post(f'{base}/ch-main/approve', headers={'Origin': ORIGIN}, timeout=20,
                   json={'approval_id': valid_id, 'approved': True})
    check('POST 缺 CSRF token → 拒绝（非 2xx）', r.status_code >= 400,
          {'http': r.status_code, 'code': err(r.json())})

    # ---------- MAJOR-01 失败 → failed → 重试 ----------
    r = admin.post(f'{base}/ch-fail/approve', headers=ah, timeout=30,
                   json={'approval_id': rt.fail_id, 'approved': True})
    check('runner 抛错 → 502（COMMAND_REJECTED），不是 200',
          r.status_code == 502 and err(r.json()) == 'COMMAND_REJECTED',
          {'http': r.status_code, 'code': err(r.json())})
    r = admin.get(f'{base}/ch-fail/approvals', headers=ah, timeout=10)
    item = next((i for i in r.json()['items'] if i['id'] == rt.fail_id), None)
    check('失败后派生状态 failed（列表可见，claim 已释放）',
          item is not None and item['status'] == 'failed' and item['executed'] is False,
          {'item': item and {k: item.get(k) for k in ('id', 'status', 'executed')}})
    r = admin.post(f'{base}/ch-fail/approve', headers=ah, timeout=20,
                   json={'approval_id': rt.fail_id, 'approved': False})
    check('failed 项拒绝 → 409 ALREADY_DECIDED',
          r.status_code == 409 and err(r.json()) == 'ALREADY_DECIDED',
          {'http': r.status_code, 'code': err(r.json())})
    rt.fail_flag['fail'] = False
    r = admin.post(f'{base}/ch-fail/approve', headers=ah, timeout=30,
                   json={'approval_id': rt.fail_id, 'approved': True})
    check('修好后再次批准 → 200 executed（MAJOR-01 可重试）',
          r.status_code == 200 and (r.json().get('data') or {}).get('status') == 'executed',
          {'http': r.status_code, 'status': (r.json().get('data') or {}).get('status')})

    r = admin.post(f'{base}/ch-norun/approve', headers=ah, timeout=20,
                   json={'approval_id': rt.norun_id, 'approved': True})
    check('runner 不可用 → 503 APPROVAL_RUNNER_UNAVAILABLE',
          r.status_code == 503 and err(r.json()) == 'APPROVAL_RUNNER_UNAVAILABLE',
          {'http': r.status_code, 'code': err(r.json())})
    r = admin.get(f'{base}/ch-norun/approvals', headers=ah, timeout=10)
    item = next((i for i in r.json()['items'] if i['id'] == rt.norun_id), None)
    check('no_runner 后仍可重试（failed 派生，非 in_progress 死锁）',
          item is not None and item['status'] == 'failed',
          {'item': item and {k: item.get(k) for k in ('id', 'status')}})

    r = viewer.post(f'{base}/ch-main/approve', headers=vh, timeout=20,
                    json={'approval_id': valid_id, 'approved': True})
    check('viewer 决策 → 403 「需要全局范围权限: channels:write」',
          r.status_code == 403 and r.json()['error']['message'] == '需要全局范围权限: channels:write',
          {'http': r.status_code, 'body': r.json().get('error')})

    # ---------- 审计 / 落盘 ----------
    r = admin.get(f'{api}/audit-events?action=channel.approve&page_size=100', headers=ah, timeout=10)
    evs = r.json().get('items', []) if r.status_code == 200 else []
    outcomes = {e.get('outcome') for e in evs}
    check('审计 channel.approve 成功/失败均留痕',
          r.status_code == 200 and evs and {'success', 'failure'} <= outcomes
          and all((e.get('detail') or {}).get('approval_id') for e in evs[:5]),
          {'http': r.status_code, 'n': len(evs), 'outcomes': sorted(outcomes)})
    disk = json.loads((rt.state / 'ch-ch-main' / 'wecom_approvals.json').read_text())
    raw = disk['items'][target]
    check('Runtime 落盘对账：executed=true / decided_by=admin / status=approved',
          raw['executed'] is True and raw['decided_by'] == 'admin' and raw['status'] == 'approved',
          {'disk': {k: raw.get(k) for k in ('status', 'executed', 'decided_by')}})

    # ---------- 汇总 ----------
    failed = [c for c in CHECKS if not c['ok']]
    print('\nTOTAL=%d FAILED=%d' % (len(CHECKS), len(failed)))
    (BASE / 'probe_result.json').write_text(json.dumps(CHECKS, ensure_ascii=False, indent=1))
    server.should_exit = True
    time.sleep(0.5)
    return 0 if not failed else 1


if __name__ == '__main__':
    sys.exit(main())
