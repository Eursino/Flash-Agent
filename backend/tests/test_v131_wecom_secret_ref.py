"""v1.3.1 方案乙：企微 BotSecret 改 SecretRef 动态注入（无容器 env / 零容器操作）。

人类裁决根因：node 自动 provisioning 的容器 env 白名单
（``shared/protocols/provisioning.py::ENV_KEYS``）只有 9 个键、不含 ``FA_WECOM_*``，
因此节点上新建的 Runtime 容器永远拿不到 bot secret，长连接恒
``SECRET_ENV_MISSING`` 离线。方案甲（把 secret 静态塞进容器 env）被否决——每加一个
通道都要重启容器。

方案乙：BotSecret 改为 **SecretRef 引用**（``settings.bot_secret_ref``）。Console 在
``CONFIG_FETCH`` 应答的 ``secrets`` map 里注入明文（与 ``provider.api_key_ref`` 同口径），
Runtime 落 0600 ``secrets.json`` 后按引用解析；新增通道/轮换密钥不需要改容器 env、
重启容器，也不动 provisioning 白名单。

本文件的证伪矩阵（基线红 → 修复绿）：

1. 无容器 ``FA_WECOM_BOT_SECRET`` 时，新通道经 ref 注入**真能连上**（真实协议 Mock）；
2. 多通道各自 ref，互不串用；
3. 轮换密钥（同一 ref、新值，下一次 CONFIG_FETCH 注入后）连接被重建并用新值；
4. fail-closed：写了 ref 但未解析 → ``credential_missing``，**绝不**回落容器 env；
5. 旧配置兼容：无 ref 时 ``secret_env`` 仍生效；
6. 安全/契约：明文不进快照/日志/审计；secrets.json 0600；频道 schema/OpenAPI 含
   ``bot_secret_ref``；写入与发布校验拒绝不存在的 ref。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from sqlalchemy import select

from console.api.errors import ApiError
from console.control import handlers
from console.db.models import AuditEvent, Channel, Runtime
from console.security import secretbox
from console.services import config_service, secret_service
from runtime.channels.manager import ChannelManager
from runtime.config_store import RuntimeStateStore
from shared.protocols.channel_schema import (
    CHANNEL_SETTINGS,
    channel_settings_contract,
    normalize_channel_settings,
)
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType
from tests.test_wecom_runtime_wiring import MockWeComServer, wait_for

NOW = "2026-11-30T00:00:00Z"
MASTER_KEY = "wecom-secret-ref-master-key-32-chars!!"
#: 真实（假）凭据值：任何快照/日志/审计里都不得出现。
SECRET_VALUE = "wecom-bot-secret-REAL-VALUE"

# ---------------------------------------------------------------------------
# Runtime 侧：可编程传输（不连网，只记录 factory 收到的 secret）
# ---------------------------------------------------------------------------


class _StubTransport:
    def __init__(self, secret: str | None, connects: list[tuple[str, str | None]]) -> None:
        self.secret = secret
        self.connects = connects

    async def connect(self) -> None:
        self.connects.append(("", self.secret))

    async def recv(self) -> Any:  # 长连接空闲：阻塞到任务被取消 / 超时心跳
        await asyncio.Event().wait()

    async def heartbeat(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _StubFactory:
    """记录每次建连实际拿到的 secret（按 bot_id 关联更直观，见 ``by_bot``）。"""

    def __init__(self) -> None:
        self.connects: list[tuple[str, str | None]] = []
        self.by_bot: list[tuple[str, str | None]] = []

    def __call__(self, config: Any, secret: str | None):  # noqa: ANN001
        def _make() -> _StubTransport:
            self.by_bot.append((config.bot_id, secret))
            return _StubTransport(secret, self.connects)

        return _make


def _manager(
    tmp_path,
    *,
    secrets: dict[str, str] | None = None,
    environ: dict[str, str] | None = None,
    factory: _StubFactory | None = None,
) -> ChannelManager:
    store = RuntimeStateStore(tmp_path / "rt")
    if secrets is not None:
        store.save_secret_values(secrets)
    return ChannelManager(
        runtime_id="rt-wecom-ref",
        store=store,
        state_dir=tmp_path / "channels",
        environ=environ if environ is not None else {},
        transport_factory_factory=factory,
    )


def _channel(
    url: str = "ws://stub.invalid/ws",
    *,
    name: str = "wecom-ref",
    bot_id: str = "bot-ref",
    ref: str = "wecom-bot",
    secret_env: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "channel_type": "wecom",
        "enabled": True,
        "settings": {
            "bot_id": bot_id,
            "long_connection_url": url,
            "outbound_url": "",
            "secret_env": secret_env,
            "bot_secret_ref": ref,
            "allowed_users": ["zhangsan"],
            "require_mention": False,
            "heartbeat_seconds": 1.0,
            "reconnect_max_seconds": 0.3,
            "dedupe_ttl_seconds": 300,
            "max_segment_chars": 120,
        },
    }


# ---------------------------------------------------------------------------
# 1. 无容器 FA_WECOM_BOT_SECRET 时，经 ref 注入可真正连上（真实协议 Mock）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bot_secret_ref_connects_without_container_env(tmp_path, caplog):
    with MockWeComServer() as server:
        server.configure(secret=SECRET_VALUE)
        # 容器 env 里**没有** FA_WECOM_BOT_SECRET —— 方案乙的证伪前提。
        manager = _manager(tmp_path, secrets={"wecom-bot": SECRET_VALUE}, environ={})
        try:
            with caplog.at_level(logging.DEBUG, logger="flashagent"):
                await manager.apply_config(
                    {"channels": [_channel(server.ws_url)]}
                )
                await wait_for(
                    lambda: manager.state("wecom-ref")["connected"], label="ref 注入连接"
                )
            state = manager.state("wecom-ref")
            assert state["credential"] == "configured"
            assert state["bot_secret_ref"] == "wecom-bot"
            assert state["last_error"] is None
            assert server.state()["subscribes"] == 1
            # 明文永不进快照 / 日志（只出现引用名）
            assert SECRET_VALUE not in json.dumps(manager.snapshot(), ensure_ascii=False)
            assert SECRET_VALUE not in caplog.text
        finally:
            await manager.aclose()


# ---------------------------------------------------------------------------
# 2. 多通道各自 ref，互不串用
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_channels_resolve_their_own_refs(tmp_path):
    factory = _StubFactory()
    manager = _manager(
        tmp_path,
        secrets={"ref-a": "secret-for-a", "ref-b": "secret-for-b"},
        factory=factory,
    )
    body = {
        "channels": [
            _channel(name="wecom-a", bot_id="bot-a", ref="ref-a"),
            _channel(name="wecom-b", bot_id="bot-b", ref="ref-b"),
        ]
    }
    try:
        await manager.apply_config(body)
        await wait_for(
            lambda: manager.state("wecom-a")["connected"]
            and manager.state("wecom-b")["connected"],
            label="双通道连接",
        )
        assert dict(factory.by_bot) == {
            "bot-a": "secret-for-a",
            "bot-b": "secret-for-b",
        }
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 3. 轮换即时生效：同一份 settings，注入值变化 → 重建连接并用新值
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_secret_rotation_rebuilds_connection_with_new_value(tmp_path):
    factory = _StubFactory()
    store = RuntimeStateStore(tmp_path / "rt")
    store.save_secret_values({"wecom-bot": "old-secret-value"})
    manager = ChannelManager(
        runtime_id="rt-wecom-ref",
        store=store,
        state_dir=tmp_path / "channels",
        environ={},
        transport_factory_factory=factory,
    )
    body = {"channels": [_channel()]}
    try:
        await manager.apply_config(body)
        await wait_for(lambda: manager.state("wecom-ref")["connected"], label="首次连接")
        first = manager.channels["wecom-ref"].connection
        assert [secret for _, secret in factory.by_bot] == ["old-secret-value"]

        # 同一份配置 + 同一凭据：幂等收敛，不重建连接。
        await manager.apply_config(body)
        assert manager.channels["wecom-ref"].connection is first

        # 密钥轮换：下一次 CONFIG_FETCH 注入新值（settings 完全没变）。
        store.save_secret_values({"wecom-bot": "rotated-secret-value"})
        await manager.apply_config(body)
        await wait_for(
            lambda: manager.channels["wecom-ref"].connection is not first,
            label="凭据变化触发重建",
        )
        await wait_for(lambda: manager.state("wecom-ref")["connected"], label="轮换后连接")
        assert [secret for _, secret in factory.by_bot] == [
            "old-secret-value",
            "rotated-secret-value",
        ]
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 4. fail-closed：写了 ref 未解析 → credential_missing，绝不回落容器 env
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unresolved_ref_fails_closed_and_never_falls_back_to_env(tmp_path):
    factory = _StubFactory()
    manager = _manager(
        tmp_path,
        secrets={},
        # 容器 env 里**有**值也不能被偷用。
        environ={"FA_WECOM_BOT_SECRET": "must-not-be-used"},
        factory=factory,
    )
    try:
        await manager.apply_config(
            {"channels": [_channel(
                "wss://openws.work.weixin.qq.com",
                ref="ghost-ref", secret_env="FA_WECOM_BOT_SECRET",
            )]}
        )
        state = manager.state("wecom-ref")
        assert state["status"] == "credential_missing"
        assert state["credential"] == "missing"
        assert state["last_error"] == "SECRET_REF_UNRESOLVED:ghost-ref"
        assert factory.by_bot == [], "ref 未解析时不得尝试任何连接"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 5. 旧配置兼容：无 ref 时 secret_env 仍生效
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_secret_env_still_works_without_ref(tmp_path):
    factory = _StubFactory()
    manager = _manager(
        tmp_path,
        secrets=None,
        environ={"FA_WECOM_BOT_SECRET": "legacy-env-secret"},
        factory=factory,
    )
    try:
        await manager.apply_config(
            {"channels": [_channel(ref="", secret_env="FA_WECOM_BOT_SECRET")]}
        )
        await wait_for(lambda: manager.state("wecom-ref")["connected"], label="旧 env 连接")
        assert [secret for _, secret in factory.by_bot] == ["legacy-env-secret"]
    finally:
        await manager.aclose()


def test_injected_secrets_file_is_0600(tmp_path):
    store = RuntimeStateStore(tmp_path / "rt")
    store.save_secret_values({"wecom-bot": SECRET_VALUE})
    path = tmp_path / "rt" / "secrets.json"
    assert path.exists()
    assert path.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# 6. Console 侧：schema / 注入 / 审计 / 校验
# ---------------------------------------------------------------------------


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def test_channel_contract_exposes_bot_secret_ref(app):
    spec = CHANNEL_SETTINGS["wecom"]["bot_secret_ref"]
    assert spec.default == ""
    assert spec.max_length == 128
    assert spec.secret is True
    contract = channel_settings_contract()["channel_types"]["wecom"]
    assert contract["defaults"]["bot_secret_ref"] == ""
    assert contract["keys"]["bot_secret_ref"]["secret_reference"] is True
    cleaned = normalize_channel_settings("wecom", {"bot_secret_ref": "wecom-bot"})
    assert cleaned == {"bot_secret_ref": "wecom-bot"}
    # OpenAPI settings-schema 内联契约同步（前端据此生成表单/类型）
    paths = app.openapi()["paths"]
    path = next(p for p in paths if p.endswith("/channels/settings-schema"))
    keys = paths[path]["get"]["x-channel-settings-contract"]["channel_types"]["wecom"]["keys"]
    assert keys["bot_secret_ref"]["default"] == ""
    assert keys["bot_secret_ref"]["secret_reference"] is True


def test_runtime_self_allowed_refs_cover_channel_settings():
    from console.api.routes.runtime_self import _referenced_secret_refs

    refs = _referenced_secret_refs(
        {
            "provider": {"api_key_ref": "pv-key"},
            "channels": [
                {"settings": {"bot_secret_ref": "wecom-bot", "bot_id": "b"}},
                {"settings": {"bot_id": "b2"}},
            ],
        }
    )
    assert refs == {"pv-key", "wecom-bot"}


def _seed_runtime_with_channel(
    app, *, ref: str = "wecom-bot", with_secret: bool = True
) -> str:
    """Runtime + 企微通道（settings.bot_secret_ref）+ 已发布配置版本。"""
    factory = app.state.session_factory
    body = default_runtime_config()
    with factory() as db:
        db.add(
            Runtime(
                id="rt-wecom-ref",
                name="rt-wecom-ref",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json=json.dumps(["wecom_ws"]),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        db.flush()
        if with_secret:
            secret_service.create_secret(db, name=ref, value=SECRET_VALUE)
        db.add(
            Channel(
                id="ch-wecom-ref",
                name="wecom-ref",
                channel_type="wecom",
                runtime_id="rt-wecom-ref",
                settings_json=json.dumps({"bot_id": "bot-ref", "bot_secret_ref": ref}),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        template = config_service.create_template(
            db, name="tpl-wecom-ref", scope_type="runtime", scope_id="rt-wecom-ref",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="v1", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def _fetch(app, version_id: str) -> dict[str, Any]:
    with app.state.session_factory() as db:
        ack = handlers._handle_config_fetch(
            db,
            device_type="runtime",
            device_id="rt-wecom-ref",
            envelope=Envelope(
                type=EnvelopeType.CONFIG_FETCH, payload={"version_id": version_id}
            ),
            settings=app.state.settings,
        )
        db.commit()
        return ack.payload["result"]


def test_config_fetch_injects_channel_bot_secret_and_audits(app, master_key):
    version_id = _seed_runtime_with_channel(app)
    result = _fetch(app, version_id)
    assert result["secrets"] == {"wecom-bot": SECRET_VALUE}
    entry = result["body"]["channels"][0]
    assert entry["settings"]["bot_secret_ref"] == "wecom-bot"
    # 配置体（body）里永远只有引用名；明文只出现在一次性 `secrets` 注入字段。
    assert SECRET_VALUE not in json.dumps(result["body"], ensure_ascii=False)

    with app.state.session_factory() as db:
        audits = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "secret.inject")
        ).all()
        assert audits, "解析必须写审计（名称/来源）"
        assert {a.outcome for a in audits} == {"success"}
        assert all(a.actor_type == "runtime" for a in audits)
        dumped = json.dumps(
            [{"detail": a.detail_json, "target": a.target_id} for a in audits],
            ensure_ascii=False,
        )
        assert "wecom-bot" in dumped
        assert "config_fetch" in dumped
        assert SECRET_VALUE not in dumped


def test_config_fetch_rejects_unresolved_channel_ref(app, master_key):
    version_id = _seed_runtime_with_channel(app, ref="ghost-ref", with_secret=False)
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            handlers._handle_config_fetch(
                db,
                device_type="runtime",
                device_id="rt-wecom-ref",
                envelope=Envelope(
                    type=EnvelopeType.CONFIG_FETCH,
                    payload={"version_id": version_id},
                ),
                settings=app.state.settings,
            )
    assert excinfo.value.code == "CONFIG_INVALID"
    assert "bot_secret_ref" in excinfo.value.message


def test_channel_write_rejects_unknown_bot_secret_ref(client, admin_headers, app, master_key):
    factory = app.state.session_factory
    with factory() as db:
        db.add(
            Runtime(
                id="rt-api", name="rt-api", status="online", runtime_version="0.1.0",
                protocol_version="1.0", capabilities_json=json.dumps(["wecom_ws"]),
                created_at=NOW, updated_at=NOW,
            )
        )
        db.commit()

    missing = client.post(
        "/api/v1/channels",
        json={
            "name": "wecom-bad-ref",
            "channel_type": "wecom",
            "settings": {"bot_id": "bot-api", "bot_secret_ref": "ghost-ref"},
        },
        headers=admin_headers,
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["error"]["code"] == "SECRET_REF_NOT_FOUND"
    assert "bot_secret_ref" in missing.json()["error"]["message"]

    with factory() as db:
        secret_service.create_secret(db, name="wecom-bot", value=SECRET_VALUE)
        db.commit()

    created = client.post(
        "/api/v1/channels",
        json={
            "name": "wecom-good-ref",
            "channel_type": "wecom",
            "settings": {"bot_id": "bot-api", "bot_secret_ref": "wecom-bot"},
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    payload = created.json()["data"]
    assert payload["settings"]["bot_secret_ref"] == "wecom-bot"
    assert SECRET_VALUE not in created.text
