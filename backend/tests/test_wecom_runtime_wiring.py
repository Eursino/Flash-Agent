"""DEF-008：企微通道 Runtime 接线（mock_wecom 协议级集成 + 契约）。

覆盖范围（与 lead 指令一致，**不连接真实企微**）：

1. capabilities 声明 ``wecom_ws``/``channels``，readiness 不再 CAPABILITY_WECOM_MISSING；
2. ``channels`` 进入 ``config:effective``（含 SecretRef 引用，无明文）；
3. Runtime 按生效配置实例化长连接：连接 / 心跳 15s(测试中缩短) / 断线重连退避；
4. 入站 → Runner → 分段回复（max_segment_chars）→ 回执；
5. 写任务审批（write_approval_required）：挂起 → 批准 → 只执行一次；
6. 出站发送：HTTP 网关与长连接回帧两种形态、按段投递；
7. 凭据缺失（SecretRef 未注入）时明确拒绝连接，绝不假装连上；
8. channel settings 契约端点（类型/默认值/范围）与未知键 400 行为。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn

from console.services import readiness_service
from mocks.mock_wecom import app as mock_wecom_app
from runtime.channels.manager import ChannelManager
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
# Mock 企微长连接服务（真实 WebSocket，进程内 uvicorn）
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
        self.reset()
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

    def reset(self) -> None:
        state = mock_wecom_app.state
        state.clients.clear()
        state.acked.clear()
        state.queue.clear()
        state.outbound.clear()
        state.dropped = 0
        state.heartbeats = 0

    def state(self) -> dict[str, Any]:
        return httpx.get(f"{self.http}/__mock/state", timeout=5).json()

    def push(self, **payload: Any) -> dict[str, Any]:
        return httpx.post(f"{self.http}/__mock/push", json=payload, timeout=5).json()

    def drop(self) -> None:
        httpx.post(f"{self.http}/__mock/drop", timeout=5)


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


def test_effective_config_schema_accepts_channels():
    import jsonschema

    body = {
        "schema_version": "1.0",
        "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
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
        "reconnect_max_seconds", "heartbeat_seconds", "long_connection_url",
        "outbound_url", "secret_env",
    }
    wecom = CHANNEL_SETTINGS["wecom"]
    missing = adapter_keys - set(wecom)
    assert not missing, f"白名单缺少适配器键: {sorted(missing)}"
    # 反向也对齐：除显式标记 deprecated 的历史键外，白名单不得有适配器不消费的键
    active = {key for key, spec in wecom.items() if not spec.deprecated}
    assert active == adapter_keys, f"白名单与适配器不一致: {sorted(active ^ adapter_keys)}"
    assert {key for key, spec in wecom.items() if spec.deprecated} == {"app_id", "agent_id"}
    # 全部键都能被适配器正确消费（默认值 + 键名一致）
    cfg = WeComConfig.from_settings(
        {key: spec.default for key, spec in wecom.items()}, runtime_id="rt"
    )
    assert cfg.max_segment_chars == 1200
    assert cfg.heartbeat_seconds == 15
    assert cfg.reconnect_max_seconds == 30
    assert cfg.require_mention is True
    assert cfg.write_approval_required is True
    contract = channel_settings_contract()
    assert contract["unknown_key_behavior"]["status"] == 400
    assert contract["channel_types"]["wecom"]["defaults"]["max_segment_chars"] == 1200


def test_normalize_channel_settings_rejects_unknown_key():
    from shared.protocols.channel_schema import ChannelSettingError

    with pytest.raises(ChannelSettingError) as excinfo:
        normalize_channel_settings("wecom", {"allow_from": ["a"]})
    assert excinfo.value.code == "INVALID_CHANNEL_SETTING"
    assert "未知设置" in excinfo.value.message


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
        session.add(Channel(
            id="ch-wecom-1", name="wecom-main", channel_type="wecom",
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
    # SecretRef 只以引用形态出现，配置体里没有任何密钥明文
    assert not entry.get("secret_ref")
    assert "BOT_SECRET_VALUE" not in serialized

    # 通道登记后 readiness 不再因缺少 wecom_ws 能力阻断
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
        session.add(Channel(id="ch-cmd", name="wecom-cmd", channel_type="wecom",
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
# 3. Runtime 长连接：连接 / 心跳 / 重连
# ---------------------------------------------------------------------------
async def test_manager_connects_heartbeats_and_reconnects(tmp_path, wecom_server):
    manager = make_manager(tmp_path)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, heartbeat_seconds=0.6,
            reconnect_max_seconds=1.0,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="长连接建立")
        assert wecom_server.state()["clients"] == 1

        # 心跳：空闲超过 heartbeat_seconds 主动 ping，mock 收到并回 pong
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
    """即使历史配置存了 >30s，运行期退避也夹在 30s（WC-002 硬上限）。"""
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
    """契约层把 reconnect_max_seconds 限制在 1~30（与需求硬上限一致）。"""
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
    # 边界值 30 合法
    ok = client.post(
        "/api/v1/channels",
        json={"name": "wecom-cap-ok", "channel_type": "wecom",
              "settings": {"reconnect_max_seconds": 30}},
        headers=admin_headers,
    )
    assert ok.status_code == 201, ok.text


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
# 4. 入站 → Runner → 分段回复 / 去重
# ---------------------------------------------------------------------------
async def test_inbound_runs_through_runner_and_splits_segments(tmp_path, wecom_server):
    calls: list[tuple[str, str]] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append((session_key, text))
        return "答" * 300  # 300 字 / 120 = 3 段

    manager = make_manager(tmp_path, runner=runner,
                           long_connection_url=wecom_server.ws_url,
                           max_segment_chars=120)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=120,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="你好", user_id="zhangsan", msg_id="m-seg-1")

        acked = await wait_for(lambda: wecom_server.state()["acked"].get("m-seg-1"),
                               label="入站回执")
        assert acked["status"] == "replied"
        assert len(acked["segments"]) == 3
        assert "".join(acked["segments"]) == "答" * 300
        assert calls and calls[0][0].startswith("rt-wecom|wecom|zhangsan|dm:zhangsan")
    finally:
        await manager.aclose()


async def test_duplicate_message_is_not_reprocessed(tmp_path, wecom_server):
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "收到"

    manager = make_manager(tmp_path, runner=runner,
                           long_connection_url=wecom_server.ws_url)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="重复消息", user_id="zhangsan", msg_id="dup-1", duplicate=1)

        await wait_for(lambda: wecom_server.state()["acked"].get("dup-1"), label="首次回执")
        await asyncio.sleep(0.4)  # 给重复帧足够时间被处理（若未去重则会再次调 runner）
        assert len(calls) == 1, f"重复 msg_id 不应重复执行 runner: {calls}"
    finally:
        await manager.aclose()


async def test_write_task_requires_approval_then_executes_once(tmp_path, wecom_server):
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建 T-100"

    manager = make_manager(tmp_path, runner=runner,
                           long_connection_url=wecom_server.ws_url)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, write_approval_required=True,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="帮我创建一张工单", user_id="zhangsan", msg_id="w-1")
        acked = await wait_for(lambda: wecom_server.state()["acked"].get("w-1"),
                               label="审批挂起回执")
        assert acked["status"] == "approval_required"
        approval_id = acked["approval_id"]
        assert approval_id
        assert calls == [], "写任务在审批前不得执行"

        pending = manager.approvals("wecom-main")
        assert [item["id"] for item in pending["pending"]] == [approval_id]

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


# ---------------------------------------------------------------------------
# 5. 出站发送
# ---------------------------------------------------------------------------
async def test_outbound_send_via_http_gateway_segments(tmp_path, wecom_server):
    manager = make_manager(tmp_path, long_connection_url=wecom_server.ws_url)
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
        records = wecom_server.state()["outbound"]
        assert len(records) == 3
        assert [item["segment_index"] for item in records] == [0, 1, 2]
        assert all(item["gateway"] == "http" for item in records)
        assert manager.state("wecom-main")["outbound_sent"] == 3
    finally:
        await manager.aclose()


async def test_outbound_send_over_long_connection(tmp_path, wecom_server):
    manager = make_manager(tmp_path, long_connection_url=wecom_server.ws_url)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=1000,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        result = await manager.send("wecom-main", text="群里的播报",
                                    chat_type="group", chat_id="group-1")
        assert result["ok"] is True and result["mode"] == "ws"
        records = wecom_server.state()["outbound"]
        assert records and records[-1]["gateway"] == "ws"
        assert records[-1]["chat_id"] == "group-1"
    finally:
        await manager.aclose()


async def test_not_connected_outbound_reports_failure(tmp_path):
    manager = make_manager(tmp_path)  # 无 long_connection_url / outbound_url
    try:
        await manager.apply_config(channel_config(long_connection_url="", outbound_url=""))
        result = await manager.send("wecom-main", text="hi", user_id="zhangsan")
        assert result["ok"] is False
        assert result["mode"] == "ws"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 6. 凭据（SecretRef 注入点）缺失必须明确拒绝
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


async def test_credential_from_env_is_used_but_never_exposed(tmp_path, wecom_server):
    manager = make_manager(tmp_path, environ={"FA_WECOM_BOT_SECRET": "s3cr3t-value"})
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, secret_env="FA_WECOM_BOT_SECRET",
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="带凭据连接")
        snapshot = json.dumps(manager.snapshot())
        assert "s3cr3t-value" not in snapshot
        assert manager.state("wecom-main")["credential"] == "configured"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 7. Runtime 启动即按已生效配置恢复通道（进程重启语义）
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
        assert payload["generation"] >= 1
        ready = api.get("/ready").json()
        assert ready["status"] == "ok"
        assert "wecom_ws" in ready["capabilities"]
        assert ready["channels"][0]["connected"] is True
        assert wecom_server.state()["clients"] == 1
    # 关闭后长连接必须断开（不留悬挂任务）
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and wecom_server.state()["clients"] != 0:
        time.sleep(0.05)
    assert wecom_server.state()["clients"] == 0
