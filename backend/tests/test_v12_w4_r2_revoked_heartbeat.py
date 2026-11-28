"""v1.2 W4-R2-FIX-BE：P1-1 软注销被心跳覆盖 + 注销主动断连（连带 P2-1 已注销可达）。

证伪口径（基线 ``45eb61d`` 红 → 修复绿）：

- 基线 ``runtime_service.record_heartbeat`` 直接拿 ``payload.status`` 写库、不校验
  ``revoked`` → 软注销后 10–15s 的第一条心跳把 ``status`` 写回 ``online``（P1-1），
  于是 deprovision 409 ``RUNTIME_NOT_REVOKED`` / purge「online 不可删除」/ 容量无法释放；
- 基线注销只撤销凭证与注册令牌，**已建立的控制 WS 不断开**（``authenticate_device``
  只在握手时校验），被注销设备的控制通道仍可收发；
- 修复后：心跳对 ``revoked`` 回 403 ``RUNTIME_REVOKED``（Node 同口径 ``NODE_REVOKED``，
  与 HELLO 一致）、不写任何列；注销主动 ``hub.disconnect`` 控制连接；即便断连投递失败，
  第一条 ``revoked`` NACK 也会让 Hub 立即断开该连接（纵深防御）；
- 连带 P2-1：``revoked`` 终态 Runtime 仍可读（``include_revoked`` / 详情）且
  deprovision/purge 可达，同时 ``online`` 的 deprovision 闸不被放宽。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from starlette.websockets import WebSocketDisconnect

from console.api.errors import ApiError
from console.db.models import Node, Runtime
from console.services import runtime_service
from shared.protocols.envelope import Envelope, EnvelopeType, make_envelope

CAPABLE = ["docker_api", "supervisor", "labels", "container_provision"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------
class FakeWebSocket:
    """记录出站信封与关闭事实的假控制连接。"""

    def __init__(self) -> None:
        self.sent: list[Envelope] = []
        self.closed = False
        self.close_code: int | None = None

    async def send_text(self, text: str) -> None:
        self.sent.append(Envelope.parse(text))

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.close_code = code

    def find(self, type_: EnvelopeType) -> list[Envelope]:
        return [envelope for envelope in self.sent if envelope.type is type_]

    def last(self, type_: EnvelopeType) -> Envelope:
        found = self.find(type_)
        assert found, f"未收到 {type_.value}，已收到 {[e.type.value for e in self.sent]}"
        return found[-1]


def seed_node(app, *, status: str = "online", capabilities: list[str] | None = None) -> str:
    node_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Node(
                id=node_id,
                name=f"node-{node_id[:8]}",
                host_label="host-a",
                status=status,
                version="1.2.0",
                protocol_version="1.0",
                capabilities_json=json.dumps(capabilities or CAPABLE),
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return node_id


def seed_runtime(app, *, status: str = "pending", node_id: str | None = None) -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=node_id,
                name=f"rt-{runtime_id[:8]}",
                status=status,
                runtime_version="",
                protocol_version="",
                capabilities_json="[]",
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def register_runtime(app, *, name: str | None = None, node_id: str | None = None) -> tuple[str, str]:
    """走真实注册链路（令牌 → 消费 → 注册）返回 (runtime_id, 设备凭证明文)。"""
    runtime_id = seed_runtime(app, status="pending", node_id=node_id)
    with app.state.session_factory() as db:
        enrollment = runtime_service.issue_enrollment_token(
            db, device_type="runtime", target_id=runtime_id
        )
        db.commit()
        consumed = runtime_service.consume_enrollment_token(
            db, enrollment.raw_token, device_type="runtime"
        )
        _, credential = runtime_service.register_runtime(
            db,
            enrollment=consumed,
            runtime_name=name or f"rt-{runtime_id[:8]}",
            node_id=node_id,
            runtime_version="1.2.0",
            protocol_version="1.0",
            capabilities=["flash"],
        )
        db.commit()
    return runtime_id, credential.raw_credential


def hello_wire(runtime_id: str, *, sequence: int = 1) -> str:
    return make_envelope(
        EnvelopeType.HELLO,
        payload={
            "device_id": runtime_id,
            "device_type": "runtime",
            "version": "1.2.0",
            "protocol_version": "1.0",
            "capabilities": ["flash"],
        },
        runtime_id=runtime_id,
        sequence=sequence,
    ).wire()


def heartbeat_wire(runtime_id: str | None, *, node_id: str | None = None,
                   sequence: int = 2, status: str = "online") -> str:
    return make_envelope(
        EnvelopeType.HEARTBEAT,
        payload={"status": status, "components": {"provider": "ok"}},
        runtime_id=runtime_id,
        node_id=node_id,
        sequence=sequence,
    ).wire()


def wait_until(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    """轮询等待（断连协程投递回控制连接所在 loop，HTTP 响应返回时可能尚未执行）。"""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def set_status(app, runtime_id: str, status: str) -> None:
    """绕过 API 直接改库，模拟「注销瞬间连接尚未断开」的窗口。"""
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.status = status
        db.add(runtime)
        db.commit()


# ---------------------------------------------------------------------------
# P1-1：心跳不得复活 revoked（Runtime / Node 同口径）
# ---------------------------------------------------------------------------
async def test_revoked_runtime_heartbeat_rejected_and_not_resurrected(app) -> None:
    runtime_id = seed_runtime(app, status="pending")
    ws = FakeWebSocket()
    connection = await app.state.hub.register("runtime", runtime_id, ws)
    await app.state.hub.handle_raw(connection, hello_wire(runtime_id))
    ws.last(EnvelopeType.WELCOME)

    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.status == "online"
        last_seen_before = runtime.last_seen_at

    # 软注销（连接还在：基线正是这个窗口里被心跳复活）
    set_status(app, runtime_id, "revoked")

    await app.state.hub.handle_raw(connection, heartbeat_wire(runtime_id))

    # 基线红：心跳被 ACK 且 status 写回 online；修复绿：终态保持、无写库
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.status == "revoked"
        assert runtime.last_seen_at == last_seen_before
    nack = ws.last(EnvelopeType.NACK)
    assert nack.payload["error_code"] == "RUNTIME_REVOKED"
    assert nack.payload["ok"] is False
    assert ws.find(EnvelopeType.ACK) == []
    # 纵深防御：revoked NACK 后 Hub 立即断开该连接
    assert ws.closed is True
    assert app.state.hub.is_online("runtime", runtime_id) is False


async def test_revoked_node_heartbeat_rejected_and_not_resurrected(app) -> None:
    node_id = seed_node(app, status="revoked")
    ws = FakeWebSocket()
    connection = await app.state.hub.register("node", node_id, ws)

    await app.state.hub.handle_raw(connection, heartbeat_wire(None, node_id=node_id, sequence=1))

    with app.state.session_factory() as db:
        node = db.get(Node, node_id)
        assert node.status == "revoked"  # 基线：被写回 online
    nack = ws.last(EnvelopeType.NACK)
    assert nack.payload["error_code"] == "NODE_REVOKED"
    assert ws.closed is True


async def test_revoked_runtime_hello_still_rejected(app) -> None:
    """HELLO / heartbeat 两处 revoked 校验必须同口径（403 + 同一错误码）。"""
    runtime_id = seed_runtime(app, status="revoked")
    ws = FakeWebSocket()
    connection = await app.state.hub.register("runtime", runtime_id, ws)

    await app.state.hub.handle_raw(connection, hello_wire(runtime_id))

    nack = ws.last(EnvelopeType.NACK)
    assert nack.payload["error_code"] == "RUNTIME_REVOKED"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id).status == "revoked"


# ---------------------------------------------------------------------------
# P1-1：注销主动断开已建立的控制 WS + 凭证失效
# ---------------------------------------------------------------------------
def test_revoke_disconnects_live_control_ws_and_invalidates_credential(client, admin_headers) -> None:
    app = client.app
    node_id = seed_node(app)
    runtime_id, credential = register_runtime(app, node_id=node_id)

    with client.websocket_connect(
        "/api/v1/control/connect/runtime", headers={"x-device-credential": credential}
    ) as ws:
        ws.send_text(hello_wire(runtime_id))
        welcome = json.loads(ws.receive_text())
        assert welcome["type"] == EnvelopeType.WELCOME.value
        assert app.state.hub.is_online("runtime", runtime_id) is True

        revoked = client.delete(f"/api/v1/runtimes/{runtime_id}", headers=admin_headers)
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["data"]["status"] == "revoked"

        # 基线红：连接保持打开（后续心跳把状态写回 online）；修复绿：服务端主动断连
        assert wait_until(lambda: app.state.hub.is_online("runtime", runtime_id) is False), (
            "注销后控制连接仍在 Hub 里（基线 P1-1）"
        )
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()

    assert app.state.hub.is_online("runtime", runtime_id) is False
    with app.state.session_factory() as db:
        # 断连收尾的 mark_device_offline 不得把 revoked 写回 offline
        assert db.get(Runtime, runtime_id).status == "revoked"
        with pytest.raises(ApiError) as excinfo:
            runtime_service.authenticate_device(db, credential, device_type="runtime")
        assert excinfo.value.code in {"CREDENTIAL_REVOKED", "DEVICE_REVOKED"}


# ---------------------------------------------------------------------------
# P2-1：已注销 Runtime 可读且可清理（deprovision / purge），online 闸不放宽
# ---------------------------------------------------------------------------
def test_revoked_runtime_reachable_for_deprovision_and_purge(
    client, admin_headers, monkeypatch
) -> None:
    app = client.app
    node_id = seed_node(app)
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: True)

    runtime_id = seed_runtime(app, status="revoked", node_id=node_id)

    listed = client.get(
        "/api/v1/runtimes", params={"include_revoked": "true"}, headers=admin_headers
    )
    assert listed.status_code == 200, listed.text
    assert runtime_id in {row["id"] for row in listed.json()["items"]}

    by_status = client.get(
        "/api/v1/runtimes", params={"status": "revoked"}, headers=admin_headers
    )
    assert by_status.status_code == 200, by_status.text
    assert runtime_id in {row["id"] for row in by_status.json()["items"]}

    detail = client.get(f"/api/v1/runtimes/{runtime_id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["status"] == "revoked"

    deprovisioned = client.post(
        f"/api/v1/runtimes/{runtime_id}:deprovision",
        json={},
        headers={**admin_headers, "Idempotency-Key": f"dep-{uuid.uuid4()}"},
    )
    assert deprovisioned.status_code == 201, deprovisioned.text
    assert deprovisioned.json()["data"]["operation_type"] == "deprovision"

    purged_id = seed_runtime(app, status="revoked")
    purged = client.post(f"/api/v1/runtimes/{purged_id}:purge", headers=admin_headers)
    assert purged.status_code == 200, purged.text
    assert purged.json()["data"]["status_before"] == "revoked"
    assert purged.json()["data"]["deleted"] is True

    # 反向守卫：可达性不等于放宽 —— 在线 Runtime 仍必须先注销
    online_id = seed_runtime(app, status="online", node_id=node_id)
    blocked = client.post(
        f"/api/v1/runtimes/{online_id}:deprovision",
        json={},
        headers={**admin_headers, "Idempotency-Key": f"dep-{uuid.uuid4()}"},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "RUNTIME_NOT_REVOKED"
