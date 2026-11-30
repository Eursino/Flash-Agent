"""DEF-008 / MAJOR-01：企微通道 Runtime 接线（真实协议级 mock 集成 + 契约）。

覆盖范围（**不连接真实企微、不使用真实凭据**）：

1. capabilities 声明 ``wecom_ws``/``channels``，readiness 不再 CAPABILITY_WECOM_MISSING；
2. ``channels`` 按 Runtime 归属进入 ``config:effective``（含 SecretRef 引用，无明文）；
3. Runtime 按生效配置实例化长连接：``aibot_subscribe`` → 心跳 → 断线重连；
4. 入站回调（消息体在 body）→ Runner → 按**原 req_id** 分段回包；
5. 写任务审批（write_approval_required）：挂起 → 批准 → 只执行一次；
6. 出站发送：HTTP 网关与 ``aibot_send_msg`` 两种形态、按段投递；
7. 凭据缺失/错误必须明确失败，绝不假装连上；
8. 同 bot 新连接互踢：被踢方不重连（重连风暴防护）。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn

from console.services import readiness_service
from mocks.mock_wecom import app as mock_wecom_app
from mocks.mock_wecom import reset_state as reset_mock_state
from runtime.channels.manager import ChannelManager
from runtime.channels.transports import WeComBotTransport
from runtime.channels.wecom_protocol import stream_body, text_body
from runtime.config_store import RuntimeStateStore
from runtime.control_client import RuntimeClientConfig
from runtime.service import create_app as create_runtime_app
from shared.protocols.config_schema import RUNTIME_CONFIG_SCHEMA
from shared.protocols.channel_schema import (
    CHANNEL_SETTINGS,
    channel_settings_contract,
    normalize_channel_settings,
)


# ---------------------------------------------------------------------------
# 企微真实协议 Mock（真实 WebSocket，进程内 uvicorn）
# ---------------------------------------------------------------------------
class MockWeComServer:
    def __init__(self) -> None:
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.http = f"http://127.0.0.1:{self.port}"
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "MockWeComServer":
        reset_mock_state()
        config = uvicorn.Config(
            mock_wecom_app, host="127.0.0.1", port=self.port,
            log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.http}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError("mock_wecom 启动超时")

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)

    def state(self) -> dict[str, Any]:
        return httpx.get(f"{self.http}/__mock/state", timeout=5).json()

    def configure(self, **payload: Any) -> dict[str, Any]:
        return httpx.post(f"{self.http}/__mock/config", json=payload, timeout=5).json()

    def push(self, **payload: Any) -> dict[str, Any]:
        return httpx.post(f"{self.http}/__mock/push", json=payload, timeout=5).json()

    def push_event(self, **payload: Any) -> dict[str, Any]:
        """注入 ``template_card_event`` 卡片按钮点击（v1.3.1 F3 P1）。"""
        return httpx.post(f"{self.http}/__mock/push_event", json=payload, timeout=5).json()

    def card_updates_for(self, task_id: str) -> list[dict[str, Any]]:
        return [item for item in self.state()["card_updates"]
                if item.get("task_id") == task_id]

    def drop(self) -> None:
        httpx.post(f"{self.http}/__mock/drop", timeout=5)

    def outbound_records(self) -> list[dict[str, Any]]:
        return self.state()["outbound"]

    def replies_for(self, msgid: str) -> list[dict[str, Any]]:
        return [item for item in self.state()["replies"] if item.get("msgid") == msgid]


@pytest.fixture()
def wecom_server():
    with MockWeComServer() as server:
        yield server


async def wait_for(predicate, *, timeout: float = 10.0, interval: float = 0.05, label: str = ""):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        last = value
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError(f"等待超时：{label}（最后值={last!r}）")


def channel_config(**settings: Any) -> dict[str, Any]:
    base = {
        "bot_id": "bot-1",
        "allowed_users": ["zhangsan"],
        "allowed_groups": [],
        "require_mention": False,
        "ack_message": "",
        "max_segment_chars": 120,
        "write_approval_required": True,
        "dedupe_ttl_seconds": 300,
        "reconnect_max_seconds": 1.0,
        "heartbeat_seconds": 1.0,
        "secret_env": "",
    }
    base.update(settings)
    return {"channels": [{"name": "wecom-main", "channel_type": "wecom",
                          "enabled": True, "settings": base}]}


def make_manager(
    tmp_path, *, runner=None, environ: dict[str, str] | None = None, **_ignored: Any,
) -> ChannelManager:
    manager = ChannelManager(
        runtime_id="rt-wecom",
        store=RuntimeStateStore(tmp_path / "rt"),
        state_dir=tmp_path / "channels",
        runner=runner,
        environ=environ if environ is not None else {},
    )
    return manager


# ---------------------------------------------------------------------------
# 1. 能力声明 / 契约
# ---------------------------------------------------------------------------
def test_runtime_declares_wecom_ws_capability():
    capabilities = RuntimeClientConfig().capabilities
    assert "wecom_ws" in capabilities
    assert "channels" in capabilities


def test_capability_absent_when_channel_manager_not_assembled(tmp_path):
    """MINOR-06：未装配 ChannelManager 时不得声明 wecom_ws/channels。"""
    from fastapi.testclient import TestClient

    store = RuntimeStateStore(tmp_path / "rt-disabled")
    store.apply_config(
        version_id="v0", version_no=1, sha256="x",
        body={"schema_version": "1.0",
              "runner": {"mode": "fast_tool", "max_model_calls": 1, "max_tool_rounds": 0},
              "provider": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}},
        change_class="component_restart",
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt-disabled"),
                             enable_channels=False)
    with TestClient(app) as api:
        ready = api.get("/ready").json()
        assert "wecom_ws" not in ready["capabilities"]
        assert "channels" not in ready["capabilities"]
        assert ready["channels"] == []
        assert api.get("/v1/channels").json()["enabled"] is False


def test_effective_config_schema_accepts_channels():
    import jsonschema

    body = {
        "schema_version": "1.0",
        "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
        # RT-001 MAJOR-1：``provider`` 是有效配置的必填关键段（缺它会静默回落 env，
        # 见 docs/fix_log_backend_rt001_sec005_r1_majors_20261124.md）。
        "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"},
        "channels": [
            {
                "id": "ch-1", "name": "wecom-main", "channel_type": "wecom",
                "enabled": True,
                "settings": {"bot_id": "b1", "max_segment_chars": 1200},
                "secret_ref": "sec-1", "secret_ref_name": "wecom-bot-secret",
            }
        ],
    }
    jsonschema.validate(body, RUNTIME_CONFIG_SCHEMA)


def test_channel_settings_contract_covers_adapter_fields():
    """后端白名单必须覆盖适配器 ``WeComConfig`` 的全部可配键。"""
    from runtime.channels.wecom import WeComConfig

    adapter_keys = {
        "bot_id", "allowed_users", "allowed_groups", "require_mention", "ack_message",
        "max_segment_chars", "write_approval_required", "dedupe_ttl_seconds",
        # v1.1.1 FIX-F3P0：企微文本指令审批（授权名单 + 指令有效期）
        "approvers", "approval_ttl_seconds",
        # v1.3.1 F3 P1：原生审批卡片（开关 + 业务写是否也推卡）
        "approval_card_enabled", "approval_card_business_write",
        # v1.3.1 F3 P1 FIX（MINOR-1）：四眼/自批防护（默认关闭，D9）
        "require_four_eyes",
        "reconnect_max_seconds", "heartbeat_seconds", "long_connection_url",
        "outbound_url", "secret_env", "bot_secret_ref",
    }
    wecom = CHANNEL_SETTINGS["wecom"]
    missing = adapter_keys - set(wecom)
    assert not missing, f"白名单缺少适配器键: {sorted(missing)}"
    active = {key for key, spec in wecom.items() if not spec.deprecated}
    assert active == adapter_keys, f"白名单与适配器不一致: {sorted(active ^ adapter_keys)}"
    assert {key for key, spec in wecom.items() if spec.deprecated} == {"app_id", "agent_id"}
    # MINOR-05：默认值单源于契约（适配器不再自带第二套硬编码）
    cfg = WeComConfig.from_settings({}, runtime_id="rt")
    defaults = channel_settings_contract()["channel_types"]["wecom"]["defaults"]
    assert cfg.max_segment_chars == defaults["max_segment_chars"] == 1200
    assert cfg.heartbeat_seconds == defaults["heartbeat_seconds"] == 15
    assert cfg.reconnect_max_seconds == defaults["reconnect_max_seconds"] == 30
    assert cfg.write_approval_required is True
    contract = channel_settings_contract()
    assert contract["unknown_key_behavior"]["status"] == 400


def test_normalize_channel_settings_rejects_unknown_key():
    from shared.protocols.channel_schema import ChannelSettingError

    with pytest.raises(ChannelSettingError) as excinfo:
        normalize_channel_settings("wecom", {"allow_from": ["a"]})
    assert excinfo.value.code == "INVALID_CHANNEL_SETTING"
    assert "未知设置" in excinfo.value.message


def test_non_finite_number_setting_is_400(client, admin_headers):
    """MINOR-01：NaN/Infinity 契约层拒绝 → 400，不再写库触发 500。"""
    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-nan", "channel_type": "wecom",
              "settings": {"heartbeat_seconds": "nan"}},
        headers=admin_headers,
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "INVALID_CHANNEL_SETTING"


def test_long_connection_url_requires_ws_scheme_with_named_field(client, admin_headers):
    """MINOR-02：端点 scheme 口径 ws/wss，且 400 消息指名设置键（与部署文档示例一致）。"""
    for bad in ("https://qyapi.weixin.qq.com/cgi-bin/websocket", "http://127.0.0.1/ws"):
        response = client.post(
            "/api/v1/channels",
            json={"name": f"wecom-badurl-{abs(hash(bad)) % 1000}", "channel_type": "wecom",
                  "settings": {"bot_id": "bot-badurl", "long_connection_url": bad}},
            headers=admin_headers,
        )
        assert response.status_code == 400, response.text
        error = response.json()["error"]
        assert error["code"] == "INVALID_URL"
        assert "long_connection_url" in error["message"]
        assert "ws/wss" in error["message"]
    # 契约层（无 url_validator 的纯 shared 路径）用同一口径文案
    from shared.protocols.channel_schema import ChannelSettingError

    with pytest.raises(ChannelSettingError) as excinfo:
        normalize_channel_settings("wecom", {"long_connection_url": "https://example.com/ws"})
    assert "ws/wss" in excinfo.value.message
    # 正确口径（ws/wss）按部署文档示例必须 201
    ok = client.post(
        "/api/v1/channels",
        json={"name": "wecom-openws", "channel_type": "wecom",
              "settings": {"bot_id": "bot-openws",
                           "long_connection_url": "wss://openws.work.weixin.qq.com"}},
        headers=admin_headers,
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["data"]["settings"]["long_connection_url"] == "wss://openws.work.weixin.qq.com"


def test_settings_schema_endpoint_documents_wecom_keys(client, admin_headers):
    response = client.get("/api/v1/channels/settings-schema", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    wecom = data["channel_types"]["wecom"]
    for key in ("allowed_users", "allowed_groups", "require_mention", "max_segment_chars",
                "ack_message", "write_approval_required", "dedupe_ttl_seconds",
                "reconnect_max_seconds", "heartbeat_seconds", "long_connection_url",
                "outbound_url", "secret_env", "bot_id"):
        assert key in wecom["keys"], key
        assert "type" in wecom["keys"][key]
        assert "default" in wecom["keys"][key]
    assert wecom["keys"]["max_segment_chars"]["minimum"] == 100
    assert wecom["keys"]["max_segment_chars"]["maximum"] == 4096
    assert wecom["defaults"]["heartbeat_seconds"] == 15
    assert data["unknown_key_behavior"]["status"] == 400


def test_openapi_documents_channel_command_contract(app):
    """OpenAPI 里能看到 send/test/connect 端点与内联的 settings 契约（前端对齐入口）。"""
    spec = app.openapi()
    paths = spec["paths"]
    for suffix in ("/channels/{channel_id}/status", "/channels/{channel_id}/connect",
                   "/channels/{channel_id}/test", "/channels/{channel_id}/send"):
        assert any(path.endswith(suffix) for path in paths), suffix
    schema_path = next(p for p in paths if p.endswith("/channels/settings-schema"))
    extension = paths[schema_path]["get"]["x-channel-settings-contract"]
    wecom = extension["channel_types"]["wecom"]["keys"]
    assert wecom["max_segment_chars"]["default"] == 1200
    assert wecom["heartbeat_seconds"]["default"] == 15.0
    assert wecom["reconnect_max_seconds"]["maximum"] == 30
    assert extension["unknown_key_behavior"]["status"] == 400


def test_unknown_channel_key_still_400(client, admin_headers):
    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-def009", "channel_type": "wecom",
              "settings": {"allow_from": ["zhangsan"], "max_message_length": 1200}},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_CHANNEL_SETTING"


# ---------------------------------------------------------------------------
# 2. channels 进入 config:effective（Console 侧）
# ---------------------------------------------------------------------------
def test_channels_enter_effective_config_without_plaintext(app, admin_headers, client):
    from console.db.models import Channel, Runtime
    from console.services import config_service

    factory = app.state.session_factory
    now = "2026-11-21T00:00:00Z"
    with factory() as session:
        session.add(Runtime(id="rt-cfg", name="rt-cfg", status="online",
                            runtime_version="0.1.0", protocol_version="1.0",
                            capabilities_json=json.dumps(["fast_runner", "wecom_ws"]),
                            created_at=now, updated_at=now))
        session.commit()
        # FK 依赖需要先落 Runtime（SQLite 外键约束开启时不保证同批 flush 顺序）
        session.add(Channel(
            id="ch-wecom-1", name="wecom-main", channel_type="wecom",
            runtime_id="rt-cfg",
            settings_json=json.dumps({
                "bot_id": "bot-1", "allowed_users": ["zhangsan"],
                "max_segment_chars": 800, "heartbeat_seconds": 15,
                "long_connection_url": "wss://example.invalid/ws",
                "secret_env": "FA_WECOM_BOT_SECRET",
            }),
            created_at=now, updated_at=now,
        ))
        session.commit()
        effective = config_service.effective_config(session, "rt-cfg")

    assert "channels" in effective
    entry = effective["channels"][0]
    assert entry["name"] == "wecom-main"
    assert entry["channel_type"] == "wecom"
    assert entry["settings"]["max_segment_chars"] == 800
    assert entry["settings"]["heartbeat_seconds"] == 15
    serialized = json.dumps(effective)
    assert "wss://example.invalid/ws" in serialized
    assert not entry.get("secret_ref")
    assert "BOT_SECRET_VALUE" not in serialized

    with factory() as session:
        report = readiness_service.evaluate(session, "rt-cfg")
    assert report["ready"] is True, report["blockers"]
    assert not [b for b in report["blockers"] if b["code"] == "CAPABILITY_WECOM_MISSING"]

    with factory() as session:
        runtime = session.get(Runtime, "rt-cfg")
        runtime.capabilities_json = json.dumps(["fast_runner"])
        session.add(runtime)
        session.commit()
        degraded = readiness_service.evaluate(session, "rt-cfg")
    assert [b["code"] for b in degraded["blockers"]] == ["CAPABILITY_WECOM_MISSING"]


def test_console_channel_commands_dispatch_to_runtime(app, client, admin_headers):
    """Console 的 send/connect/status 端点把命令经控制面下发，并回传 Runtime 真实结果。"""
    from types import SimpleNamespace

    from console.db.models import Channel, Runtime

    factory = app.state.session_factory
    now = "2026-11-21T00:00:00Z"
    with factory() as session:
        session.add(Runtime(id="rt-cmd", name="rt-cmd", status="online",
                            runtime_version="0.1.0", protocol_version="1.0",
                            capabilities_json=json.dumps(["fast_runner", "wecom_ws"]),
                            created_at=now, updated_at=now))
        session.commit()
        session.add(Channel(id="ch-cmd", name="wecom-cmd", channel_type="wecom",
                            runtime_id="rt-cmd",
                            settings_json=json.dumps({"bot_id": "bot-1"}),
                            created_at=now, updated_at=now))
        session.commit()

    class FakeHub:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def is_online(self, device_type: str, device_id: str) -> bool:
            return device_type == "runtime" and device_id == "rt-cmd"

        async def send_command(self, device_type, device_id, type_, payload, *,
                               correlation_id=None, ttl_seconds=None):
            self.calls.append({"type": type_, "device": (device_type, device_id),
                               "payload": dict(payload), "correlation_id": correlation_id})
            action = payload.get("action")
            return SimpleNamespace(payload={"ok": True, "result": {
                "ok": True, "action": action,
                "channel": {"name": payload.get("channel"), "connected": True},
                "segments": 2 if action == "send" else 0,
                "delivery": {"sent": 2} if action == "send" else {},
            }})

    hub = FakeHub()
    original = app.state.hub
    app.state.hub = hub
    try:
        sent = client.post(
            "/api/v1/channels/ch-cmd/send",
            json={"text": "你好", "chat_type": "single", "user_id": "zhangsan"},
            headers=admin_headers,
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["data"]["segments"] == 2
        call = hub.calls[-1]
        assert call["type"] == "CHANNEL_COMMAND"
        assert call["device"] == ("runtime", "rt-cmd")
        assert call["payload"]["action"] == "send"
        assert call["payload"]["text"] == "你好"
        assert call["payload"]["user_id"] == "zhangsan"

        connected = client.post("/api/v1/channels/ch-cmd/connect", json={},
                                headers=admin_headers)
        assert connected.status_code == 200, connected.text
        assert hub.calls[-1]["payload"]["action"] == "connect"

        status = client.get("/api/v1/channels/ch-cmd/status", headers=admin_headers)
        assert status.status_code == 200, status.text
        assert hub.calls[-1]["payload"]["action"] == "state"
    finally:
        app.state.hub = original


# ---------------------------------------------------------------------------
# 3. Runtime 长连接：订阅 / 心跳 / 重连
# ---------------------------------------------------------------------------
async def test_manager_subscribes_heartbeats_and_reconnects(tmp_path, wecom_server):
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, heartbeat_seconds=0.6,
            reconnect_max_seconds=1.0,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="长连接建立")
        state = wecom_server.state()
        assert state["clients"] == 1
        assert state["subscribes"] == 1, "必须先 aibot_subscribe 才能收消息"
        assert manager.state("wecom-main")["subscribed"] is True
        assert manager.state("wecom-main")["protocol"] == "wecom_aibot_ws"

        # 心跳：空闲超过 heartbeat_seconds 主动发 cmd=ping，mock 回 ack
        await wait_for(lambda: wecom_server.state()["heartbeats"] >= 1,
                       label="客户端心跳 ping")
        assert manager.state("wecom-main")["status"] == "connected"

        # 断线重连：mock 主动断开所有连接
        wecom_server.drop()
        await wait_for(lambda: manager.state("wecom-main")["reconnects"] >= 1,
                       label="重连计数")
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="重连成功")
        state = manager.state("wecom-main")
        assert state["recent_reconnect_delays"], "退避延迟必须可观测"
        assert max(state["reconnect_max_seconds"], 0) <= 30
        await wait_for(lambda: wecom_server.state()["clients"] == 1, label="mock 侧连接恢复")
        await wait_for(lambda: wecom_server.state()["subscribes"] >= 2,
                       label="重连后重新订阅")
    finally:
        await manager.aclose()


async def test_manager_reconnect_backoff_is_capped(tmp_path):
    """连接不可达时退避不超过 reconnect_max_seconds（≤30s 约束）。"""
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url="ws://127.0.0.1:9/ws", reconnect_max_seconds=0.3,
            heartbeat_seconds=1.0,
        ))
        await wait_for(lambda: len(manager.state("wecom-main")["recent_reconnect_delays"]) >= 2,
                       timeout=5, label="重连退避")
        delays = manager.state("wecom-main")["recent_reconnect_delays"]
        assert all(delay <= 0.3 for delay in delays), delays
    finally:
        await manager.aclose()


async def test_reconnect_backoff_never_exceeds_hard_cap(tmp_path):
    from runtime.channels.wecom import RECONNECT_MAX_CAP_SECONDS, WeComConfig, WeComLongConnection
    from runtime.channels.wecom import WeComChannel

    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url="ws://127.0.0.1:9/ws", reconnect_max_seconds=300,
        ))
        record = manager._record("wecom-main")
        assert record is not None and record.connection is not None
        assert record.connection.max_backoff_seconds == RECONNECT_MAX_CAP_SECONDS

        cfg = WeComConfig.from_settings(
            {"reconnect_max_seconds": 300, "bot_id": "b"}, runtime_id="rt",
        )
        conn = WeComLongConnection(WeComChannel(cfg), lambda: None)  # type: ignore[arg-type]
        assert conn.max_backoff_seconds == 30.0
    finally:
        await manager.aclose()


def test_contract_rejects_reconnect_cap_above_30(client, admin_headers):
    from shared.protocols.channel_schema import ChannelSettingError

    spec = CHANNEL_SETTINGS["wecom"]["reconnect_max_seconds"]
    assert spec.maximum == 30
    assert spec.default == 30.0
    with pytest.raises(ChannelSettingError):
        normalize_channel_settings("wecom", {"reconnect_max_seconds": 300})

    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-cap", "channel_type": "wecom",
              "settings": {"reconnect_max_seconds": 300}},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_CHANNEL_SETTING"
    ok = client.post(
        "/api/v1/channels",
        json={"name": "wecom-cap-ok", "channel_type": "wecom",
              "settings": {"reconnect_max_seconds": 30}},
        headers=admin_headers,
    )
    assert ok.status_code == 201, ok.text


async def test_heartbeat_ack_loss_triggers_reconnect(tmp_path, wecom_server):
    """心跳 ack 连续丢失 → 判链路已死并重连（不是无限挂在死连接上）。"""
    wecom_server.configure(silent_ping=True)
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, heartbeat_seconds=0.4,
            reconnect_max_seconds=0.3,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="首次连接")
        await wait_for(lambda: wecom_server.state()["heartbeats"] >= 2,
                       label="两次心跳（均无 ack）")
        await wait_for(lambda: manager.state("wecom-main")["reconnects"] >= 1,
                       timeout=10, label="心跳超时后重连")
        wecom_server.configure(silent_ping=False)
        await wait_for(lambda: manager.state("wecom-main")["connected"], timeout=10,
                       label="恢复后重新连上")
    finally:
        await manager.aclose()


async def test_config_change_rebuilds_connection_and_removal_stops(tmp_path, wecom_server):
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=120,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="首次连接")

        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=200,
        ))
        state = manager.state("wecom-main")
        assert state["status"] in {"connecting", "connected", "reconnecting"}
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="重建后连接")
        assert manager.applied_generation >= 2

        await manager.apply_config({"channels": []})
        assert manager.snapshot() == []
        await wait_for(lambda: wecom_server.state()["clients"] == 0, label="连接被关闭")
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 4. 入站回调 → Runner → 原 req_id 分段回包 / 去重
# ---------------------------------------------------------------------------
async def test_inbound_callback_responds_with_original_req_id(tmp_path, wecom_server):
    calls: list[tuple[str, str]] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append((session_key, text))
        return "答" * 300  # 300 字 / 120 = 3 段

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=120,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        pushed = wecom_server.push(text="你好", user_id="zhangsan", msg_id="m-seg-1")

        replies = await wait_for(lambda: wecom_server.replies_for("m-seg-1"), label="回包")
        joined = "".join(item["text"] for item in replies)
        assert joined == "答" * 300, f"len={len(joined)} texts={[len(i['text']) for i in replies]}"
        assert [item["text"] for item in replies] == ["答" * 120, "答" * 120, "答" * 60]
        assert {item["req_id"] for item in replies} == set(pushed["req_ids"])
        # DEF-014：消息回调的正式回复类型是 stream（text 会被真实网关 40008 拒收）
        assert all(item["msgtype"] == "stream" for item in replies)
        assert all(item["body"]["stream"]["finish"] is True for item in replies)
        # 协议级 Mock 会拒绝未知 req_id：这里必须没有任何 rejected
        assert wecom_server.state()["rejected"] == []
        assert calls and calls[0][0].startswith("rt-wecom|wecom|zhangsan|dm:zhangsan")
    finally:
        await manager.aclose()


async def test_duplicate_callback_is_not_reprocessed(tmp_path, wecom_server):
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "收到"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        # 同一 msgid 重投两次（不同 req_id，模拟服务端补发）
        wecom_server.push(text="重复消息", user_id="zhangsan", msg_id="dup-1", duplicate=1)

        await wait_for(lambda: wecom_server.replies_for("dup-1"), label="首次回包")
        await asyncio.sleep(0.4)
        assert len(wecom_server.replies_for("dup-1")) == 1, "重复 msgid 不应重复回包"
        assert len(calls) == 1, f"重复 msg_id 不应重复执行 runner: {calls}"
    finally:
        await manager.aclose()


async def test_empty_allowed_users_allows_inbound_over_long_connection(tmp_path, wecom_server):
    """v1.1.1 FIX-D9 效果级（人类裁决，覆盖 AUD-004）：空白名单 → 入站被完整处理并回包。

    走真实长连接协议链（aibot 回调注入 → ChannelManager → WeComChannel → 回包），
    只把企微网关换成协议级 Mock；断言的是「用户可感知效果」而不是函数返回值。
    基线 b81a007 这里是「拒绝 + 回执未配置允许用户 + 0 runner 调用」，已被人类裁决撤销。
    """
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "收到"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, allowed_users=[],
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="你好", user_id="anyone-default", msg_id="d9-ws-1")

        replies = await wait_for(lambda: wecom_server.replies_for("d9-ws-1"),
                                 label="空白名单放行回包")
        assert "".join(item["text"] for item in replies) == "收到"
        assert calls == ["你好"], f"空白名单必须调用 runner：{calls}"
        assert wecom_server.state()["rejected"] == []
    finally:
        await manager.aclose()


async def test_write_task_requires_approval_then_executes_once(tmp_path, wecom_server):
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建 T-100"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, write_approval_required=True,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="帮我创建一张工单", user_id="zhangsan", msg_id="w-1")
        replies = await wait_for(lambda: wecom_server.replies_for("w-1"), label="审批挂起回包")
        assert "approval_id=" in replies[0]["text"]
        approval_id = re.search(r"approval_id=([0-9a-f-]{36})", replies[0]["text"]).group(1)
        assert calls == [], "写任务在审批前不得执行"

        pending = manager.approvals("wecom-main")
        assert [item["id"] for item in pending["pending"]] == [approval_id]
        # DEF-015：``items`` 与 Console 列表契约同源（pending 也能看到完整字段）
        listed = pending["items"]
        assert [item["id"] for item in listed] == [approval_id]
        assert listed[0]["status"] == "pending"
        assert listed[0]["executed"] is False
        assert listed[0]["text"] == "帮我创建一张工单"
        assert listed[0]["msg_id"] == "w-1"
        assert listed[0]["user_id"] == "zhangsan"
        assert listed[0]["created_at"] and listed[0]["decided_at"] is None

        first = await manager.approve("wecom-main", approval_id=approval_id,
                                      approved=True, decided_by="admin")
        assert first["ok"] is True
        assert first["result"]["status"] == "executed"
        assert calls == ["帮我创建一张工单"]

        again = await manager.approve("wecom-main", approval_id=approval_id,
                                      approved=True, decided_by="admin")
        assert again["result"]["status"] == "already_executed"
        assert calls == ["帮我创建一张工单"], "重复审批不得重复执行（幂等）"
    finally:
        await manager.aclose()


async def test_rejection_delivers_receipt_over_long_connection(tmp_path, wecom_server):
    """BUG-R4-002：拒绝必须像批准一样主动投递回执（真实长连接 ``aibot_send_msg``）。

    R4 J2-11 的失败形态：replies 只有 ack + 待审批提示，outbound 只有批准那条。
    这里验证拒绝后 outbound 出现拒绝说明，且重复拒绝不重复投递。
    """
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建 T-200"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, write_approval_required=True,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="请删除测试记录 B", user_id="zhangsan", msg_id="r4-ws-1")
        replies = await wait_for(lambda: wecom_server.replies_for("r4-ws-1"),
                                 label="审批挂起回包")
        approval_id = re.search(r"approval_id=([0-9a-f-]{36})", replies[0]["text"]).group(1)
        assert wecom_server.outbound_records() == [], "挂起阶段不得主动发送"

        rejected = await manager.approve("wecom-main", approval_id=approval_id,
                                         approved=False, decided_by="qa_tester")
        assert rejected["ok"] is True
        assert rejected["result"]["status"] == "rejected"
        delivery = rejected["result"]["delivery"]
        assert delivery["ok"] is True, f"拒绝回执必须真的投递出去：{delivery}"
        assert delivery["mode"] == "ws" and delivery["sent"] >= 1
        assert calls == [], "拒绝路径不得执行业务写"
        outbound = wecom_server.outbound_records()
        assert len(outbound) == delivery["sent"]
        assert outbound[-1]["gateway"] == "ws"
        assert outbound[-1]["chatid"] == "zhangsan"
        assert outbound[-1]["body"]["msgtype"] == "markdown"
        sent_text = outbound[-1]["body"]["markdown"]["content"]
        assert "审批已拒绝" in sent_text
        assert "请删除测试记录 B" in sent_text
        assert wecom_server.state()["rejected"] == []

        # 幂等：重复拒绝不重复投递
        before = len(wecom_server.outbound_records())
        again = await manager.approve("wecom-main", approval_id=approval_id,
                                      approved=False, decided_by="qa_tester")
        assert again["result"]["status"] == "already_decided"
        assert len(wecom_server.outbound_records()) == before, \
            "already_decided 不得重复投递拒绝说明"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 5. 出站发送
# ---------------------------------------------------------------------------
async def test_outbound_send_via_http_gateway_segments(tmp_path, wecom_server):
    manager = make_manager(tmp_path)
    outbound_url = f"{wecom_server.http}/__mock/outbound"
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url,
            outbound_url=outbound_url, max_segment_chars=100,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        result = await manager.send("wecom-main", text="字" * 250,
                                    chat_type="single", user_id="zhangsan")
        assert result["ok"] is True
        assert result["segments"] == 3
        assert result["mode"] == "http"
        records = wecom_server.outbound_records()
        assert len(records) == 3
        assert [item["segment_index"] for item in records] == [0, 1, 2]
        assert all(item["gateway"] == "http" for item in records)
        assert manager.state("wecom-main")["outbound_sent"] == 3
    finally:
        await manager.aclose()


async def test_outbound_send_over_long_connection_uses_aibot_send_msg(tmp_path, wecom_server):
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=1000,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        result = await manager.send("wecom-main", text="群里的播报",
                                    chat_type="group", chat_id="group-1")
        assert result["ok"] is True and result["mode"] == "ws"
        records = wecom_server.outbound_records()
        assert records and records[-1]["gateway"] == "ws"
        assert records[-1]["chatid"] == "group-1"
        assert records[-1]["body"]["msgtype"] == "markdown"
        assert records[-1]["body"]["markdown"]["content"] == "群里的播报"
        assert wecom_server.state()["rejected"] == []
    finally:
        await manager.aclose()


async def test_not_connected_outbound_reports_failure(tmp_path):
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(long_connection_url="", outbound_url=""))
        result = await manager.send("wecom-main", text="hi", user_id="zhangsan")
        assert result["ok"] is False
        assert result["mode"] == "ws"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 6. 凭据：缺失/错误必须明确失败；正确凭据走订阅帧且不外泄
# ---------------------------------------------------------------------------
async def test_missing_credential_blocks_long_connection(tmp_path, wecom_server):
    manager = make_manager(tmp_path, environ={})
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, secret_env="FA_WECOM_BOT_SECRET",
        ))
        state = manager.state("wecom-main")
        assert state["status"] == "credential_missing"
        assert state["credential"] == "missing"
        assert state["last_error"] == "SECRET_ENV_MISSING:FA_WECOM_BOT_SECRET"
        connect = await manager.connect("wecom-main")
        assert connect["ok"] is False
        assert connect["error_code"] == "CHANNEL_CREDENTIAL_MISSING"
        assert wecom_server.state()["clients"] == 0, "凭据缺失时不得建立连接"
    finally:
        await manager.aclose()


async def test_official_gateway_requires_secret(tmp_path):
    """fail-closed：指向官方网关但无密钥时不尝试匿名连接。"""
    manager = make_manager(tmp_path, environ={})
    try:
        await manager.apply_config(channel_config(
            long_connection_url="wss://openws.work.weixin.qq.com", secret_env="",
        ))
        state = manager.state("wecom-main")
        assert state["status"] == "credential_missing"
        assert state["last_error"] == "SECRET_REQUIRED_FOR_REAL_GATEWAY"
    finally:
        await manager.aclose()


async def test_wrong_credential_is_rejected_by_subscribe(tmp_path, wecom_server):
    wecom_server.configure(secret="expected-secret")
    manager = make_manager(tmp_path, environ={"FA_WECOM_BOT_SECRET": "wrong-secret"})
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url,
            secret_env="FA_WECOM_BOT_SECRET", reconnect_max_seconds=0.3,
        ))
        await wait_for(
            lambda: "AUTHENTICATION_FAILED" in (manager.state("wecom-main")["last_error"] or ""),
            label="订阅被拒",
        )
        state = wecom_server.state()
        assert state["clients"] == 0
        assert state["subscribes"] == 0
        assert "subscribe_rejected" in state["errors"]
    finally:
        await manager.aclose()


async def test_successful_reconnect_clears_stale_last_error(tmp_path, wecom_server):
    """MINOR-07：断线留下 last_error 后重连成功必须清零（/status 不显示陈旧错误）。"""
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, reconnect_max_seconds=0.3,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="首次连接")
        assert manager.state("wecom-main")["last_error"] is None
        # 同一条连接对象上制造一次断线：last_error 被写入，随后自动重连成功
        wecom_server.drop()
        await wait_for(
            lambda: manager.state("wecom-main")["last_error"] is not None, label="断线留错误",
        )
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="重连成功")
        assert manager.state("wecom-main")["last_error"] is None
        assert wecom_server.state()["subscribes"] >= 2
    finally:
        await manager.aclose()


async def test_credential_from_env_is_used_but_never_exposed(tmp_path, wecom_server):
    wecom_server.configure(secret="s3cr3t-value")
    manager = make_manager(tmp_path, environ={"FA_WECOM_BOT_SECRET": "s3cr3t-value"})
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, secret_env="FA_WECOM_BOT_SECRET",
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="带凭据连接")
        snapshot = json.dumps(manager.snapshot())
        assert "s3cr3t-value" not in snapshot
        assert manager.state("wecom-main")["credential"] == "configured"
        assert wecom_server.state()["subscribes"] == 1
    finally:
        await manager.aclose()


async def test_duplicate_bot_connection_is_kicked_and_does_not_reconnect(
    tmp_path, wecom_server,
):
    """MAJOR-02 的运行期兜底：同 bot 第二个连接上线 → 旧连接被踢且不重连。"""
    first = make_manager(tmp_path / "a")
    second = make_manager(tmp_path / "b")
    try:
        await first.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, reconnect_max_seconds=0.3,
        ))
        await wait_for(lambda: first.state("wecom-main")["connected"], label="首个连接")
        await second.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, reconnect_max_seconds=0.3,
        ))
        await wait_for(lambda: second.state("wecom-main")["connected"], label="第二个连接")
        await wait_for(lambda: first.state("wecom-main")["status"] == "kicked",
                       label="旧连接被踢")
        assert wecom_server.state()["kicks"] >= 1
        first_record = first._record("wecom-main")
        await asyncio.sleep(1.0)
        assert first_record is not None and first_record.connection is not None
        assert first_record.connection.reconnects == 0, "被踢后不得重连（互踢风暴防护）"
    finally:
        await first.aclose()
        await second.aclose()


# ---------------------------------------------------------------------------
# 7. 协议级传输单测（直接对 Mock 断言 req_id 关联）
# ---------------------------------------------------------------------------
async def test_transport_rejects_respond_with_unknown_req_id(wecom_server):
    transport = WeComBotTransport(
        wecom_server.ws_url, bot_id="bot-1", secret="", heartbeat_seconds=1.0,
    )
    await transport.connect()
    try:
        assert transport.subscribed is True
        with pytest.raises(Exception) as excinfo:
            await transport.respond("aibot_callback_not_exists", {
                "msgtype": "text", "text": {"content": "hi"},
            })
        assert "RESPOND_REJECTED" in str(getattr(excinfo.value, "code", excinfo.value))
        assert wecom_server.state()["rejected"][-1]["reason"] == "unknown_req_id"
    finally:
        await transport.close()


async def test_transport_send_message_and_heartbeat(wecom_server):
    transport = WeComBotTransport(
        wecom_server.ws_url, bot_id="bot-1", secret="", heartbeat_seconds=1.0,
    )
    await transport.connect()
    try:
        ack = await transport.send_message("zhangsan", {
            "msgtype": "markdown", "markdown": {"content": "主动发送"},
        })
        assert ack.get("errcode") == 0
        await transport.heartbeat()
        assert transport.pongs >= 1
        records = wecom_server.outbound_records()
        assert records[-1]["chatid"] == "zhangsan"
    finally:
        await transport.close()


async def test_protocol_frame_sequence_and_header_req_id(tmp_path, wecom_server):
    """协议帧序列：subscribe（headers.req_id）→ ping → 原 req_id 的 respond。

    Mock 只接受 ``headers.req_id``：实现若把 req_id 放错位置会在这里被证伪。
    """
    transport = WeComBotTransport(
        wecom_server.ws_url, bot_id="bot-1", secret="dev-secret", heartbeat_seconds=1.0,
    )
    await transport.connect()
    try:
        await transport.heartbeat()
        pushed = wecom_server.push(text="帧序列", user_id="zhangsan", msg_id="m-frame-1")
        callback = await asyncio.wait_for(transport.recv(), timeout=5)
        assert callback.req_id == pushed["req_id"]
        await transport.respond(callback.req_id, stream_body("收到"))
    finally:
        await transport.close()

    frames = wecom_server.state()["frames"]
    assert frames and frames[0]["cmd"] == "aibot_subscribe", frames
    assert frames[0]["header_req_id"] is True
    assert all(frame["header_req_id"] for frame in frames), frames
    ping_index = next(
        index for index, frame in enumerate(frames) if frame["cmd"] == "ping"
    )
    respond_index = next(
        index for index, frame in enumerate(frames)
        if frame["cmd"] == "aibot_respond_msg"
    )
    assert ping_index < respond_index, frames
    assert frames[respond_index]["req_id"] == pushed["req_id"], frames
    assert wecom_server.state()["rejected"] == []


async def test_mock_rejects_frame_without_headers_req_id(wecom_server):
    """真实网关的 req_id 在 headers；只放顶层的实现必须被拒绝（协议级证伪）。"""
    websockets = pytest.importorskip("websockets")
    async with websockets.connect(wecom_server.ws_url, ping_interval=None) as ws:
        await ws.send(json.dumps({
            "cmd": "aibot_subscribe",
            "req_id": "aibot_subscribe_top_level_only",
            "body": {"bot_id": "bot-1", "secret": "dev-secret"},
        }))
        ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
    assert ack["errcode"] == 40003
    state = wecom_server.state()
    assert state["rejected"][-1]["reason"] == "missing_headers_req_id"
    assert state["subscribes"] == 0


async def test_mock_rejects_subscribe_without_credentials(wecom_server):
    """订阅帧缺 bot_id/secret 键 → 40001（真实鉴权字段不可缺省）。"""
    websockets = pytest.importorskip("websockets")
    async with websockets.connect(wecom_server.ws_url, ping_interval=None) as ws:
        await ws.send(json.dumps({
            "cmd": "aibot_subscribe",
            "headers": {"req_id": "aibot_subscribe_missing"},
            "body": {"bot_id": "bot-1"},
        }))
        ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
    assert ack["errcode"] == 40001
    assert "subscribe_missing_credentials" in wecom_server.state()["errors"]


async def test_mock_rejects_reply_body_without_msgtype(tmp_path, wecom_server):
    """回包体必须带 msgtype（真实协议形态）；结构不对 → RESPOND_REJECTED。"""
    from runtime.channels.wecom_protocol import RespondError

    transport = WeComBotTransport(
        wecom_server.ws_url, bot_id="bot-1", secret="dev-secret", heartbeat_seconds=1.0,
    )
    await transport.connect()
    try:
        pushed = wecom_server.push(text="结构校验", user_id="zhangsan", msg_id="m-body-1")
        callback = await asyncio.wait_for(transport.recv(), timeout=5)
        assert callback.req_id == pushed["req_id"]
        with pytest.raises(RespondError) as excinfo:
            await transport.respond(callback.req_id, {"text": {"content": "缺少 msgtype"}})
        assert "RESPOND_REJECTED" in str(getattr(excinfo.value, "code", excinfo.value))
        assert wecom_server.state()["rejected"][-1]["reason"] == "missing_msgtype"
    finally:
        await transport.close()


# ---------------------------------------------------------------------------
# 8. Runtime 启动即按已生效配置恢复通道（进程重启语义）
# ---------------------------------------------------------------------------
def test_runtime_service_bootstraps_channels_from_applied_config(tmp_path, wecom_server):
    from fastapi.testclient import TestClient

    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-wecom-1", version_no=1, sha256="deadbeef",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
            "provider": {"base_url": "http://127.0.0.1:9/v1", "model": "mock-small"},
            "channels": [{
                "name": "wecom-main", "channel_type": "wecom", "enabled": True,
                "settings": {
                    "bot_id": "bot-1", "long_connection_url": wecom_server.ws_url,
                    "secret_env": "", "heartbeat_seconds": 1.0,
                    "max_segment_chars": 120, "allowed_users": ["zhangsan"],
                },
            }],
        },
        change_class="component_restart",
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"))
    with TestClient(app) as api:
        deadline = time.monotonic() + 10
        payload: dict[str, Any] = {}
        while time.monotonic() < deadline:
            payload = api.get("/v1/channels").json()
            if payload["channels"] and payload["channels"][0]["connected"]:
                break
            time.sleep(0.05)
        assert payload["channels"], payload
        channel = payload["channels"][0]
        assert channel["name"] == "wecom-main"
        assert channel["connected"] is True, channel
        assert channel["subscribed"] is True, channel
        assert payload["generation"] >= 1
        ready = api.get("/ready").json()
        assert ready["status"] == "ok"
        assert "wecom_ws" in ready["capabilities"]
        assert ready["channels"][0]["connected"] is True
        assert wecom_server.state()["clients"] == 1
        assert wecom_server.state()["subscribes"] == 1
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and wecom_server.state()["clients"] != 0:
        time.sleep(0.05)
    assert wecom_server.state()["clients"] == 0
