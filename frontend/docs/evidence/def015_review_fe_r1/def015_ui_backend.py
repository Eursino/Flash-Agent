"""独立复审：真实后端长驻实例（隔离 state + 隔离 DB），供浏览器 E2E 走查。

与 def015_probe.py 同装配：真实 Console create_app + 真登录/CSRF + 真实 Runtime
CHANNEL_COMMAND → ChannelManager → WeComChannel → ApprovalStore。
预置：ch-main 5 条（executed 1 / rejected 1 / failed 1 / pending 2）。
监听 127.0.0.1:18016，凭据写入 CREDS 文件（scratch 内，审查结束删除）。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import shutil
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path('/opt/data/projects/flash-agent/backend/flash-agent-backend')
sys.path.insert(0, str(BACKEND))

BASE = Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui')
PORT = 18016
CREDS = Path('/opt/data/profiles/frontend_reviewer/cache/scratch/def015_ui/creds.json')
ADMIN_PW = 'UiAdmin-' + uuid.uuid4().hex[:12]
SCOPE_PW = 'UiScope-' + uuid.uuid4().hex[:12]
ORIGINS = 'http://127.0.0.1:5180,http://localhost:5180,http://localhost:5173'


def build_runtime(predecide: bool):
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
                raise RuntimeError('ui runner boom')
            if 'FAILME' in text and fail_flag['fail']:
                raise RuntimeError('ui runner boom (marker)')
            return f'任务已创建：{text}'

        ch = WeComChannel(cfg, state_dir=str(state / f'ch-{name}'),
                          runner=None if no_runner else runner)
        mgr.channels[name] = ChannelRuntime(config=cfg, fingerprint=name, channel=ch,
                                            status='connected')
        return ch

    ch_main = make('ch-main')
    make('ch-fail', fail=True)
    make('ch-norun', no_runner=True)
    make('ch-free', approval=False)

    async def seed():
        ids = []
        for i, (text, ctype, chat) in enumerate([
            ('新建一个测试任务：UI-A 报销汇总', 'single', ''),
            ('删除任务 UI-B', 'single', ''),
            ('修改任务 UI-C 的说明', 'group', 'ui-group-1'),
            ('新建一个测试任务：UI-D 发票明细', 'single', ''),
            ('提交任务 UI-E 的截止时间', 'single', ''),
            ('新建任务 UI-F FAILME', 'single', ''),
        ]):
            r = await ch_main.handle(InboundMessage(msg_id=f'um-{i}', user_id='ZhuJun',
                                                    chat_type=ctype, chat_id=chat, text=text))
            assert r.status == 'approval_required' and r.approval_id, r
            ids.append(r.approval_id)
        return ids

    ids = asyncio.run(seed())

    async def call(action, payload):
        result = handler(action, payload)
        if inspect.isawaitable(result):
            result = await result
        return result

    if predecide:
        # executed：UI-A
        asyncio.run(call('approve', {'channel': 'ch-main', 'approval_id': ids[0],
                                     'approved': True, 'decided_by': 'admin'}))
        # rejected：UI-C
        asyncio.run(call('approve', {'channel': 'ch-main', 'approval_id': ids[2],
                                     'approved': False, 'decided_by': 'admin'}))
        # failed：UI-F（runner 抛错 → release → failed；随后置为可成功）
        try:
            asyncio.run(call('approve', {'channel': 'ch-main', 'approval_id': ids[5],
                                         'approved': True, 'decided_by': 'admin'}))
        except RuntimeError:
            pass
        fail_flag['fail'] = False
    return SimpleNamespace(handler=handler, mgr=mgr, ids=ids, runner_calls=runner_calls,
                           fail_flag=fail_flag, state=state)


def build_console():
    from tests.conftest import upgrade
    from console.config import Settings
    from console.main import create_app

    db_path = BASE / 'console_ui.db'
    upgrade(f'sqlite:///{db_path}', 'head')
    settings = Settings(
        env='test', database_url=f'sqlite:///{db_path}', backup_dir=str(BASE / 'backups'),
        session_secret='ui-' + uuid.uuid4().hex, session_ttl_seconds=3600, cookie_secure=False,
        allowed_origins=ORIGINS, login_rate_limit_window=300, login_rate_limit_max=200,
        bootstrap_admin_username='admin', bootstrap_admin_password=ADMIN_PW,
        db_fs_guard_enabled=False, control_enabled=False,
    )
    return create_app(settings)


def wire(app, rt):
    class Hub:
        def is_online(self, device_type, device_id):
            return device_type == 'runtime' and device_id == 'rt-main'

        async def send_command(self, device_type, device_id, type_, payload, *,
                               correlation_id=None, ttl_seconds=None):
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

    app.state.hub = Hub()


def seed_db(app):
    from console.db.bootstrap import bootstrap
    from console.db.models import Channel, Role, Runtime, User, UserRole
    from console.security.passwords import hash_password
    from sqlalchemy import select

    now = '2026-11-21T00:00:00Z'
    with app.state.session_factory() as session:
        bootstrap(session, admin_username='admin', admin_password=ADMIN_PW)
        session.commit()
        role = session.scalar(select(Role).where(Role.code == 'system_admin'))
        session.add(User(id='scopeadmin-1', username='scopeadmin', display_name='scopeadmin',
                         password_hash=hash_password(SCOPE_PW), status='active',
                         created_at=now, updated_at=now))
        session.flush()
        session.add(UserRole(user_id='scopeadmin-1', role_id=role.id,
                             scope_type='runtime', scope_id='rt-main'))
        session.add(Runtime(id='rt-main', name='rt-main', status='online',
                            runtime_version='0.1.0', protocol_version='1.0',
                            capabilities_json=json.dumps(['fast_runner', 'channels']),
                            created_at=now, updated_at=now))
        session.add(Runtime(id='rt-offline', name='rt-offline', status='offline',
                            runtime_version='0.1.0', protocol_version='1.0',
                            capabilities_json=json.dumps(['channels']),
                            created_at=now, updated_at=now))
        session.commit()
        for cid, name, rt_id in (('ch-main', 'ch-main', 'rt-main'),
                                 ('ch-offline', 'ch-offline', 'rt-offline')):
            session.add(Channel(id=cid, name=name, channel_type='wecom', runtime_id=rt_id,
                                settings_json=json.dumps({'bot_id': f'bot-{name}'}),
                                created_at=now, updated_at=now))
        session.commit()


def main() -> int:
    import uvicorn

    if BASE.exists():
        shutil.rmtree(BASE)
    BASE.mkdir(parents=True, exist_ok=True)
    (BASE / 'backups').mkdir(exist_ok=True)

    rt = build_runtime(predecide=True)
    app = build_console()
    wire(app, rt)
    seed_db(app)
    CREDS.write_text(json.dumps({'admin_password': ADMIN_PW, 'scope_password': SCOPE_PW,
                                 'ids': rt.ids}, indent=1))
    print(f'READY ids={rt.ids}', flush=True)
    uvicorn.run(app, host='127.0.0.1', port=PORT, log_level='warning', access_log=False)
    return 0


if __name__ == '__main__':
    sys.exit(main())
