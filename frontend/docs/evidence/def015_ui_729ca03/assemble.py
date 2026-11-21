"""DEF-015 写审批 UI 实测共享装配：真实 Runtime 代码路径 + 真实 Console API。

Console(create_app, 真库迁移+真登录/CSRF) --hub.send_command--> runtime.service._channel_command
--> ChannelManager --(真实对象)--> WeComChannel --(真实落盘)--> ApprovalStore

通道布局：
- ch-def015  wecom-def015   rt-def015(online)  write_approval_required=true  5 条入站种子
- ch-fail    wecom-fail     rt-def015(online)  runner 首次抛错（MAJOR-01 failed→重试路径）
- ch-norun   wecom-norunner rt-def015(online)  runner=None（503 APPROVAL_RUNNER_UNAVAILABLE）
- ch-free    wecom-free     rt-def015(online)  write_approval_required=false（行为不变）
- ch-offline wecom-offline  rt-offline(offline) 503 CHANNEL_RUNTIME_OFFLINE
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path('/opt/data/projects/flash-agent/backend/flash-agent-backend')
sys.path.insert(0, str(BACKEND))
HERE = Path(__file__).resolve().parent
LOCAL = Path('/var/tmp/fa-def015-ui')
ORIGIN = 'http://localhost:5173'


def load_creds() -> dict:
    return json.loads((HERE / 'probe_creds.json').read_text())


def assemble(db_name: str = 'console.db', predecide: bool = False):
    from tests.conftest import upgrade
    from runtime.service import create_app as create_runtime_app
    from runtime.channels.manager import ChannelRuntime
    from runtime.channels.wecom import InboundMessage, WeComChannel, WeComConfig

    state = LOCAL / 'rt'
    # 隔离取证 state：重跑先清（去重/审批落盘会跨轮残留），用后即清
    if state.exists():
        import shutil
        shutil.rmtree(state)
    stub = SimpleNamespace(config=SimpleNamespace(capabilities=['flash']),
                           runtime_id='rt-def015', store=None)
    create_runtime_app(client=stub, state_dir=str(state), enable_channels=True)
    handler = stub.channel_command_handler
    mgr = stub.channel_manager
    runner_calls: list[dict] = []
    fail_flag = {'fail': True}

    def make_channel(name: str, approval_required: bool, *, fail: bool = False, no_runner: bool = False):
        settings = {
            'bot_id': f'bot-{name}', 'allowed_users': ['ZhuJun'], 'allowed_groups': [],
            'require_mention': False, 'ack_message': '已收到，正在处理',
            'max_segment_chars': 200, 'write_approval_required': approval_required,
            'dedupe_ttl_seconds': 300,
        }
        cfg = WeComConfig.from_settings(settings, runtime_id=mgr.runtime_id)

        def runner(session_key: str, text: str) -> str:
            runner_calls.append({'channel': name, 'session_key': session_key, 'text': text})
            if fail and fail_flag['fail']:
                raise RuntimeError('模拟执行失败（MAJOR-01 探针）')
            return f'测试任务已创建：{text}'

        ch = WeComChannel(cfg, state_dir=str(state / f'channels-{name}'),
                          runner=None if no_runner else runner)
        mgr.channels[name] = ChannelRuntime(config=cfg, fingerprint=name, channel=ch,
                                            status='connected')
        return ch

    ch_main = make_channel('wecom-def015', True)
    ch_fail = make_channel('wecom-fail', True, fail=True)
    make_channel('wecom-norunner', True, no_runner=True)
    ch_free = make_channel('wecom-free', False)

    def inbound(msg_id: str, text: str) -> InboundMessage:
        return InboundMessage(msg_id=msg_id, user_id='ZhuJun', chat_type='single', text=text)

    texts = [
        '新建一个测试任务：UI-WRITE-A 报销汇总',
        '删除任务 UI-WRITE-B',
        '暂停任务 UI-WRITE-C',
        '新建一个测试任务：UI-WRITE-D 发票明细',
        '更新任务 UI-WRITE-E 的截止时间',
    ]

    async def seed():
        ids = []
        for i, text in enumerate(texts):
            r = await ch_main.handle(inbound(f'm-{i}', text))
            assert r.status == 'approval_required' and r.approval_id, r
            ids.append(r.approval_id)
        f = await ch_fail.handle(inbound('m-fail', '新建一个测试任务：FAIL-RETRY'))
        n = await ch_norun.handle(inbound('m-norun', '新建一个测试任务：NO-RUNNER'))
        free = await ch_free.handle(inbound('m-free', '新建一个测试任务：FREE-WRITE'))
        return ids, f.approval_id, n.approval_id, free

    ch_norun = mgr.channels['wecom-norunner'].channel
    ids, fail_id, norun_id, free = asyncio.run(seed())
    assert free.status == 'replied'

    async def run_handler(action, payload):
        result = handler(action, payload)
        if inspect.isawaitable(result):
            result = await result
        return result

    if predecide:
        # 浏览器演示前置态：executed / rejected / failed 各一，留 3 条 pending 供 UI 操作
        asyncio.run(run_handler('approve', {'channel': 'wecom-def015', 'approval_id': ids[0],
                                            'approved': True, 'decided_by': 'admin'}))
        asyncio.run(run_handler('approve', {'channel': 'wecom-def015', 'approval_id': ids[1],
                                            'approved': False, 'decided_by': 'admin'}))
        try:
            asyncio.run(run_handler('approve', {'channel': 'wecom-fail', 'approval_id': fail_id,
                                                'approved': True, 'decided_by': 'admin'}))
        except RuntimeError:
            pass  # runner 抛错 → release(failed) → NACK，预期路径
        fail_flag['fail'] = False  # 浏览器重试可成功

    # ---------------- Console 侧 --------------------------------------------
    from console.config import Settings
    from console.main import create_app

    LOCAL.mkdir(parents=True, exist_ok=True)
    (LOCAL / 'backups').mkdir(exist_ok=True)
    db_path = LOCAL / db_name
    for suffix in ('', '-wal', '-shm'):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    db_url = f'sqlite:///{db_path}'
    upgrade(db_url, 'head')
    creds = load_creds()
    settings = Settings(
        env='test', database_url=db_url, backup_dir=str(LOCAL / 'backups'),
        session_secret=creds['session_secret'],
        session_ttl_seconds=3600, cookie_secure=False,
        allowed_origins=f'{ORIGIN},http://localhost:8000,http://127.0.0.1:5173',
        login_rate_limit_window=60, login_rate_limit_max=50,
        bootstrap_admin_username='admin', bootstrap_admin_password=creds['admin_password'],
        db_fs_guard_enabled=False,
    )
    app = create_app(settings)

    class RealHub:
        """把 Console 下发的 CHANNEL_COMMAND 真正交给 Runtime 的 _channel_command。"""

        def __init__(self) -> None:
            self.calls: list[dict] = []

        def is_online(self, device_type: str, device_id: str) -> bool:
            return device_type == 'runtime' and device_id == 'rt-def015'

        async def send_command(self, device_type, device_id, type_, payload, *,
                               correlation_id=None, ttl_seconds=None):
            self.calls.append({'type': type_, 'payload': dict(payload)})
            # 镜像 runtime/control_client._handle_channel_command：设备侧异常统一转
            # NACK（COMMAND_REJECTED），不向 Console 抛错（Console 据此 502）。
            try:
                result = handler(payload['action'], payload)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:  # noqa: BLE001
                return SimpleNamespace(payload={
                    'ok': False, 'result': {},
                    'error_code': 'COMMAND_REJECTED',
                    'message': f'通道命令执行失败: {type(exc).__name__}',
                })
            ok = bool(result.get('ok', True))
            return SimpleNamespace(payload={
                'ok': ok, 'result': result,
                'error_code': result.get('error_code') or ('OK' if ok else 'COMMAND_REJECTED'),
                'message': result.get('message') or '',
            })

    hub = RealHub()
    app.state.hub = hub

    from console.db.bootstrap import bootstrap
    from console.db.models import Channel, Role, Runtime, User, UserRole
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode
    from sqlalchemy import select

    now = '2026-11-21T00:00:00Z'
    with app.state.session_factory() as session:
        bootstrap(session, admin_username='admin', admin_password=creds['admin_password'])
        session.commit()
        for username, role_code, password in (
            ('viewer', RoleCode.VIEWER, creds['viewer_password']),
            ('tester', RoleCode.TESTER, creds['tester_password']),
        ):
            role = session.scalar(select(Role).where(Role.code == role_code.value))
            session.add(User(id=f'{username}-1', username=username, display_name=username,
                             password_hash=hash_password(password), status='active',
                             created_at=now, updated_at=now))
            session.flush()
            session.add(UserRole(user_id=f'{username}-1', role_id=role.id,
                                 scope_type='global', scope_id=''))
        session.add(Runtime(id='rt-def015', name='rt-def015', status='online',
                            runtime_version='0.1.0', protocol_version='1.0',
                            capabilities_json=json.dumps(['fast_runner', 'channels']),
                            created_at=now, updated_at=now))
        session.add(Runtime(id='rt-offline', name='rt-offline', status='offline',
                            runtime_version='0.1.0', protocol_version='1.0',
                            capabilities_json=json.dumps(['channels']),
                            created_at=now, updated_at=now))
        session.commit()
        for cid, name, rt in (
            ('ch-def015', 'wecom-def015', 'rt-def015'),
            ('ch-fail', 'wecom-fail', 'rt-def015'),
            ('ch-norun', 'wecom-norunner', 'rt-def015'),
            ('ch-free', 'wecom-free', 'rt-def015'),
            ('ch-offline', 'wecom-offline', 'rt-offline'),
        ):
            session.add(Channel(id=cid, name=name, channel_type='wecom', runtime_id=rt,
                                settings_json=json.dumps({'bot_id': f'bot-{name}'}),
                                created_at=now, updated_at=now))
        session.commit()

    return SimpleNamespace(app=app, mgr=mgr, hub=hub, handler=run_handler, ids=ids,
                           fail_id=fail_id, norun_id=norun_id, runner_calls=runner_calls,
                           fail_flag=fail_flag, ch_main=ch_main, state=state, creds=creds,
                           db_path=db_path)
