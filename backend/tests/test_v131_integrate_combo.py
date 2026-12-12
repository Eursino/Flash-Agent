"""v1.3.1 INTEGRATE：audit × secret-ref × http-catalog **特性交集**用例（t_157414cf）。

三条 v1.3.1 修复线各自独立审查通过，但**组合**在一起时可能出现「互相推翻 fail-closed」
的回归（例如为了注入凭据放松了写工具闸门，或写面关闭顺手吞掉了决策审计）。本文件只
断言交集语义，不重复各自分支已有的单点用例：

1. **一份生效配置，三面同源**：Console ``CONFIG_FETCH`` 吐出的 body 里
   ``channels[].settings.bot_secret_ref`` 只有引用名、明文只在一次性 ``secrets`` map；
   **同一份 body** 交给通道工具目录，得到含 ``http_request`` 且写工具受闸门的目录；
   **同一份 body** 交给 Runtime 通道管理器，在**无容器 env** 下用注入值真建连长连接。
2. **fail-closed 不被组合放松**：
   - 引用解析不到 → Console ``CONFIG_INVALID``（发布/下发前暴露），Runtime 侧
     ``credential_missing`` 且**绝不**回落 ``secret_env``；
   - 写面未声明 → 目录**不下发**写工具（连接成功也不等于写面可达）；
   - 决策审计照常产出（审计是旁路，不因工具目录/凭据路径变化而消失）。
3. **卡片决策 → Console 审计落库**：用同一份（ref 形态的）通道 settings 建
   ``WeComChannel``，卡片点击产生 ``channel.approve``，经 ``ChannelDecisionAuditClient``
   **真实打到 Console ASGI app**（设备凭据）→ ``fa_audit_events`` 有行，且
   ``detail.channel_id`` 通过通道名映射回被种子化的通道行。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from console.api.errors import ApiError
from console.control import handlers
from console.db.models import AuditEvent, Channel, Runtime
from console.security import secretbox
from console.services import config_service, runtime_service, secret_service
from runtime.channel_audit import ChannelDecisionAuditClient
from runtime.channel_tools import build_channel_tool_payloads, http_tool_specs
from runtime.channels.manager import ChannelManager
from runtime.channels.wecom import WeComChannel
from runtime.channels.wecom_protocol import CARD_ACTION_APPROVE, parse_card_action
from runtime.config_store import RuntimeStateStore
from shared.protocols.channel_audit import AUDIT_ACTION
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType
from tests.test_v131_f3_card import _card_callback, _config, _pending_approval
from tests.test_wecom_runtime_wiring import MockWeComServer, wait_for

NOW = "2026-11-30T00:00:00Z"
MASTER_KEY = "integrate-combo-master-key-32-chars!!"
#: 真实（假）凭据值：快照/日志/审计/配置体里都不得出现。
SECRET_VALUE = "combo-bot-secret-REAL-VALUE"
RUNTIME_ID = "rt-combo"
CHANNEL_ID = "ch-combo"
CHANNEL_NAME = "wecom-combo"
REF = "wecom-bot"


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


# ---------------------------------------------------------------------------
# 种子：Runtime（声明 http_tool 能力）+ 企微通道（bot_secret_ref）+ 已发布版本
# ---------------------------------------------------------------------------
def _seed(
    app,
    *,
    ref: str = REF,
    with_secret: bool = True,
    ws_url: str = "ws://127.0.0.1:9/ws",
    http_enabled: bool = True,
    allow_write: bool = True,
) -> dict[str, Any]:
    factory = app.state.session_factory
    body = default_runtime_config()
    body["tools"] = {
        **(body.get("tools") or {}),
        # M-02：``allowed: []`` 是「一个都不授权」（None 才是不过滤）。真实部署要显式授权，
        # 否则通道目录按设计为空 —— 组合用例要看的是**写面闸门**，不是授权列表。
        "allowed": ["http_request", "http_request_write", "local_exec"],
        "http_request": {"enabled": http_enabled, "allow_write": allow_write},
    }
    with factory() as db:
        db.add(
            Runtime(
                id=RUNTIME_ID,
                name=RUNTIME_ID,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                # http_tool 能力：Console 才会把 tools.http_request 下发（否则被能力门禁剔除）
                capabilities_json=json.dumps(["wecom_ws", "http_tool"]),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        db.flush()
        if with_secret:
            secret_service.create_secret(db, name=ref, value=SECRET_VALUE)
        db.add(
            Channel(
                id=CHANNEL_ID,
                name=CHANNEL_NAME,
                channel_type="wecom",
                runtime_id=RUNTIME_ID,
                settings_json=json.dumps(
                    {
                        "bot_id": "bot-combo",
                        "long_connection_url": ws_url,
                        "bot_secret_ref": ref,
                        "allowed_users": ["ZhuJun"],
                        "write_approval_required": True,
                        "approvers": ["ZhuJun=alice"],
                    }
                ),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        template = config_service.create_template(
            db, name="tpl-combo", scope_type="runtime", scope_id=RUNTIME_ID,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="v1", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        credential = runtime_service.issue_device_credential(
            db, device_type="runtime", device_id=RUNTIME_ID
        ).raw_credential
        db.commit()
        return {"version_id": version.id, "credential": credential}


def _fetch(app, version_id: str) -> dict[str, Any]:
    with app.state.session_factory() as db:
        ack = handlers._handle_config_fetch(
            db,
            device_type="runtime",
            device_id=RUNTIME_ID,
            envelope=Envelope(
                type=EnvelopeType.CONFIG_FETCH, payload={"version_id": version_id}
            ),
            settings=app.state.settings,
        )
        db.commit()
        return ack.payload["result"]


def _names(payloads: list[dict[str, Any]]) -> set[str]:
    return {item["name"] for item in payloads}


# ---------------------------------------------------------------------------
# 1. 一份生效配置：ref 注入 + 目录 http 同源 + 无容器 env 真连上
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_combo_fetch_body_drives_injection_catalog_and_connection(
    app, master_key, tmp_path
):
    with MockWeComServer() as server:
        server.configure(secret=SECRET_VALUE)
        seed = _seed(app, ws_url=server.ws_url)
        fetched = _fetch(app, seed["version_id"])
        body = fetched["body"]

        # ① secret-ref：配置体只有引用名，明文只出现在一次性 secrets map
        channel_entry = body["channels"][0]
        assert channel_entry["settings"]["bot_secret_ref"] == REF
        assert fetched["secrets"] == {REF: SECRET_VALUE}
        assert SECRET_VALUE not in json.dumps(body, ensure_ascii=False)

        # ② http-catalog：同一份 body → 目录含 http 读工具，写工具受默认闸门
        closed = _names(await build_channel_tool_payloads(body))
        assert "http_request" in closed, (closed, body.get("tools"))
        assert "http_request_write" not in closed, "写面未声明时写工具不得下发（fail-closed）"
        opened = _names(await build_channel_tool_payloads(body, write_tools_enabled=True))
        assert "http_request_write" in opened, opened

        # ③ secret-ref 注入 → 真建连（容器 env 为空，证明不依赖 FA_WECOM_BOT_SECRET）
        store = RuntimeStateStore(tmp_path / "rt")
        store.save_secret_values(fetched["secrets"])
        manager = ChannelManager(
            runtime_id=RUNTIME_ID,
            store=store,
            state_dir=tmp_path / "channels",
            environ={},
        )
        try:
            await manager.apply_config(body)
            await wait_for(
                lambda: manager.state(CHANNEL_NAME)["connected"], label="组合：ref 注入建连"
            )
            state = manager.state(CHANNEL_NAME)
            assert state["credential"] == "configured"
            assert state["bot_secret_ref"] == REF
            assert state["last_error"] is None
            assert server.state()["subscribes"] == 1
            # 明文不进快照（只出现引用名）
            assert SECRET_VALUE not in json.dumps(manager.snapshot(), ensure_ascii=False)
            # 连接成功不改变写面闸门：目录仍然不给写工具
            assert "http_request_write" not in _names(
                await build_channel_tool_payloads(body)
            )
        finally:
            await manager.aclose()


# ---------------------------------------------------------------------------
# 2. 三条 fail-closed 同时成立，互不推翻
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_combo_unresolved_ref_keeps_three_fail_closed(app, master_key, tmp_path):
    # ① 引用解析不到 → 下发前 409（CONFIG_INVALID），不把「配了不生效」放上线
    seed = _seed(app, ref="ghost-ref", with_secret=False)
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            handlers._handle_config_fetch(
                db,
                device_type="runtime",
                device_id=RUNTIME_ID,
                envelope=Envelope(
                    type=EnvelopeType.CONFIG_FETCH,
                    payload={"version_id": seed["version_id"]},
                ),
                settings=app.state.settings,
            )
    assert excinfo.value.code == "CONFIG_INVALID"
    assert "bot_secret_ref" in excinfo.value.message

    # ② 写面未声明 → 即使 allow_write=true 也不下发写工具（与密钥状态无关）
    enabled = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}
    assert {spec.name for spec in http_tool_specs(enabled)} == {"http_request"}
    assert _names(await build_channel_tool_payloads(enabled)) == {"http_request"}

    # ③ Runtime 侧：有 ref 但没解析到 → credential_missing，**绝不**回落容器 env
    from runtime.channels.manager import ChannelManager as _CM

    decoy = "env-decoy-must-not-be-used"
    store = RuntimeStateStore(tmp_path / "rt-fc")
    store.save_secret_values({})  # 注入 map 为空（Console 因 409 根本不下发）
    manager = _CM(
        runtime_id=RUNTIME_ID,
        store=store,
        state_dir=tmp_path / "ch-fc",
        environ={"FA_WECOM_BOT_SECRET": decoy},
    )
    body = {
        "channels": [
            {
                "name": CHANNEL_NAME,
                "channel_type": "wecom",
                "enabled": True,
                "settings": {
                    "bot_id": "bot-fc",
                    "long_connection_url": "ws://127.0.0.1:9/ws",
                    "bot_secret_ref": "ghost-ref",
                    "secret_env": "FA_WECOM_BOT_SECRET",
                },
            }
        ]
    }
    try:
        await manager.apply_config(body)
        state = manager.state(CHANNEL_NAME)
        assert state["status"] == "credential_missing"
        assert state["credential"] == "missing"
        assert state["connected"] is False
        assert state["last_error"] == "SECRET_REF_UNRESOLVED:ghost-ref"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 3. 卡片决策 → 审计落库（与 ref 通道、http 目录同一份场景）
# ---------------------------------------------------------------------------
async def _runner(session_key: str, text: str) -> str:  # noqa: ARG001
    return "任务已创建"


@pytest.mark.asyncio
async def test_combo_card_decision_audit_lands_console_for_ref_channel(
    app, master_key, tmp_path
):
    seed = _seed(app)
    fetched = _fetch(app, seed["version_id"])
    settings = dict(fetched["body"]["channels"][0]["settings"])
    assert settings["bot_secret_ref"] == REF

    # 审计客户端：真实打到 Console ASGI app（设备凭据），不是 MockTransport
    audit_client = ChannelDecisionAuditClient(
        console_url="http://console.test",
        credential=seed["credential"],
        runtime_id=RUNTIME_ID,
        state_dir=tmp_path,
        client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), **kw
        ),
    )
    # 用**同一份 ref 形态的 settings** 建通道（组合：凭据路径与审计路径共用一套配置）
    channel = WeComChannel(
        _config(
            name=CHANNEL_NAME,
            runtime_id=RUNTIME_ID,
            **{k: v for k, v in settings.items() if k != "name"},
        ),
        runner=_runner,
        state_dir=tmp_path / "ch",
        audit_sink=audit_client.record,
    )
    item = _pending_approval(channel)
    action = parse_card_action(
        _card_callback(
            item["id"], event_key=CARD_ACTION_APPROVE, user_id="ZhuJun",
            msg_id="evt-combo-1",
        )
    )
    result = await channel.handle_card_action(action)
    assert result["decided"] is True
    assert audit_client.sent == 1, audit_client.last_error

    with app.state.session_factory() as db:
        rows = list(
            db.scalars(select(AuditEvent).where(AuditEvent.action == AUDIT_ACTION)).all()
        )
    assert len(rows) == 1, rows
    row = rows[0]
    assert row.actor_type == "runtime"
    assert row.runtime_id == RUNTIME_ID
    assert row.target_id == item["id"]
    detail = json.loads(row.detail_json)
    assert detail["source"] == "wecom_card"
    assert detail["decision"] == "approved"
    assert detail["decided_by"] == "alice", "approvers 映射后的 Console 账号"
    assert detail["channel_id"] == CHANNEL_ID, "通道名 → Console 通道 id 映射"
    # 明文不进审计
    assert SECRET_VALUE not in json.dumps(detail, ensure_ascii=False)

    # 同一场景下写面闸门仍然关着（决策/审计不改变工具下发口径）
    assert "http_request_write" not in _names(
        await build_channel_tool_payloads(fetched["body"])
    )
