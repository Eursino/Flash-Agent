"""控制协议集成测试：Hub + Dispatcher + Handlers（真实 DB、真实信封、假 WS 传输）。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone

import pytest

from console.db.models import (
    ConfigAssignment,
    ConfigVersion,
    ControlMessage,
    Node,
    Operation,
    OperationEvent,
    Runtime,
)
from console.services import config_service, operation_service, runtime_service
from shared.protocols.config_merge import body_sha256
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import (
    Envelope,
    EnvelopeType,
    ErrorCode,
    build_ack,
    make_envelope,
)

pytestmark = pytest.mark.asyncio


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[Envelope] = []
        self.closed = False
        self._event = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.sent.append(Envelope.parse(text))
        self._event.set()

    async def close(self, code: int = 1000) -> None:
        self.closed = True

    async def wait_for(self, predicate, timeout: float = 5.0) -> Envelope:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            for envelope in self.sent:
                if predicate(envelope):
                    return envelope
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                continue
        raise AssertionError(f"等待消息超时，已收到: {[e.type.value for e in self.sent]}")

    def find(self, type_: EnvelopeType) -> list[Envelope]:
        return [envelope for envelope in self.sent if envelope.type is type_]


async def make_runtime(app, *, name: str = "rt-control") -> tuple[str, str]:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        node = Node(
            id="node-1", name="node-1", host_label="dev", status="online", version="0.1.0",
            protocol_version="1.0", capabilities_json="[]", created_at=now(), updated_at=now(),
        )
        db.merge(node)
        db.add(
            Runtime(
                id=runtime_id, node_id="node-1", name=name, status="pending",
                runtime_version="", protocol_version="", capabilities_json="[]",
                created_at=now(), updated_at=now(),
            )
        )
        db.commit()
        enrollment = runtime_service.issue_enrollment_token(
            db, device_type="runtime", target_id=runtime_id
        )
        db.commit()
        token = enrollment.raw_token
        consumed = runtime_service.consume_enrollment_token(db, token, device_type="runtime")
        runtime, credential = runtime_service.register_runtime(
            db, enrollment=consumed, runtime_name=name, node_id="node-1",
            runtime_version="0.1.0", protocol_version="1.0", capabilities=["flash"],
        )
        db.commit()
    return runtime_id, credential.raw_credential


async def connect(app, device_type: str, device_id: str) -> tuple[FakeWebSocket, object]:
    ws = FakeWebSocket()
    connection = await app.state.hub.register(device_type, device_id, ws)
    return ws, connection


async def hello(app, connection, ws, *, device_type: str, device_id: str) -> Envelope:
    payload = {
        "device_id": device_id,
        "device_type": device_type,
        "version": "0.1.0",
        "protocol_version": "1.0",
        "capabilities": ["flash"],
    }
    if device_type == "runtime":
        payload["runtime_id"] = device_id
    else:
        payload["node_id"] = device_id
    envelope = make_envelope(
        EnvelopeType.HELLO, payload=payload,
        runtime_id=device_id if device_type == "runtime" else None,
        node_id=device_id if device_type == "node" else None,
        sequence=1,
    )
    await app.state.hub.handle_raw(connection, envelope.wire())
    welcome = await ws.wait_for(lambda e: e.type is EnvelopeType.WELCOME)
    assert welcome.payload["device_id"] == device_id
    return welcome


async def send(app, connection, seq: int, type_, payload, *, runtime_id=None, node_id=None,
               message_id=None, correlation_id=None) -> None:
    envelope = make_envelope(
        type_, payload=payload, sequence=seq, runtime_id=runtime_id, node_id=node_id,
        correlation_id=correlation_id,
    )
    if message_id:
        envelope = envelope.model_copy(update={"message_id": message_id})
    await app.state.hub.handle_raw(connection, envelope.wire())


async def ack_command(app, connection, command: Envelope, *, ok: bool = True, result=None,
                      sequences: list[int], runtime_id=None, node_id=None) -> None:
    sequences[0] += 1
    reply = build_ack(
        acked_message_id=command.message_id, ok=ok, result=result,
        runtime_id=runtime_id, node_id=node_id, correlation_id=command.correlation_id,
    ).model_copy(update={"sequence": sequences[0]})
    await app.state.hub.handle_raw(connection, reply.wire())


async def test_hello_heartbeat_replay_and_isolation(app) -> None:
    runtime_id, _ = await make_runtime(app)
    ws, connection = await connect(app, "runtime", runtime_id)
    welcome = await hello(app, connection, ws, device_type="runtime", device_id=runtime_id)
    assert welcome.payload["heartbeat_interval_seconds"] == 15
    assert welcome.payload["offline_threshold_seconds"] == 45

    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.status == "online"
        assert runtime.last_seen_at is not None
        assert db.query(ControlMessage).count() == 1

    # 重复 HELLO（同一 message_id）→ 返回既有 WELCOME，不重复执行
    hello_envelope = make_envelope(
        EnvelopeType.HELLO,
        payload={"device_id": runtime_id, "device_type": "runtime"},
        runtime_id=runtime_id, sequence=2,
    )
    await app.state.hub.handle_raw(connection, hello_envelope.wire())
    await app.state.hub.handle_raw(connection, hello_envelope.wire())
    duplicates = ws.find(EnvelopeType.WELCOME)
    assert len(duplicates) >= 3
    with app.state.session_factory() as db:
        assert db.query(ControlMessage).count() == 2

    # 心跳
    await send(app, connection, 3, EnvelopeType.HEARTBEAT, {"status": "online"},
               runtime_id=runtime_id)
    ack = await ws.wait_for(lambda e: e.type is EnvelopeType.ACK)
    assert ack.payload["ok"] is True
    assert ack.payload["result"]["applied_version_id"] is None

    # 旧序列 + 新 message_id → 重放拒绝
    await send(app, connection, 2, EnvelopeType.HEARTBEAT, {"status": "online"},
               runtime_id=runtime_id)
    nack = await ws.wait_for(lambda e: e.type is EnvelopeType.NACK)
    assert nack.payload["error_code"] == ErrorCode.SEQUENCE_REPLAY.value

    # 身份伪造 → 拒绝
    await send(app, connection, 50, EnvelopeType.HEARTBEAT, {"status": "online"},
               runtime_id="someone-else")
    nack = ws.find(EnvelopeType.NACK)[-1]
    assert nack.payload["error_code"] == ErrorCode.UNAUTHORIZED.value


async def test_config_two_phase_apply_via_dispatcher(app) -> None:
    runtime_id, _ = await make_runtime(app)
    body = default_runtime_config()
    # R6-P3-3 起发布校验拒绝越过运行期硬上限；fast_tool 用 1（合法且与默认 2 不同）
    body["runner"]["max_model_calls"] = 1
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name="rt-config", scope_type="runtime", scope_id=runtime_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="max_model_calls 1",
            created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        version_id = version.id

    ws, connection = await connect(app, "runtime", runtime_id)
    await hello(app, connection, ws, device_type="runtime", device_id=runtime_id)

    await app.state.plane.tick()
    desired = await ws.wait_for(lambda e: e.type is EnvelopeType.CONFIG_DESIRED)
    assert desired.payload["version_id"] == version_id
    assert desired.payload["sha256"]
    sequences = [1]

    await send(app, connection, 2, EnvelopeType.CONFIG_FETCH, {"version_id": version_id},
               runtime_id=runtime_id, correlation_id=version_id)
    fetch_ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("body") is not None
    )
    fetched = fetch_ack.payload["result"]
    assert fetched["body"]["runner"]["max_model_calls"] == 1
    effective_sha = body_sha256(fetched["body"])
    assert fetched["sha256"] == effective_sha

    await send(app, connection, 3, EnvelopeType.CONFIG_PREPARED,
               {"version_id": version_id, "sha256": effective_sha,
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=version_id)
    prepared_ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("stage") == "prepared"
    )
    assert prepared_ack.payload["ok"] is True
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id).apply_status == "applying"
        assignment = db.query(ConfigAssignment).filter_by(runtime_id=runtime_id).first()
        assert assignment.reconcile_status == "applying"

    await send(app, connection, 4, EnvelopeType.CONFIG_APPLIED,
               {"version_id": version_id, "sha256": effective_sha,
                "change_class": fetched["change_class"]},
               runtime_id=runtime_id, correlation_id=version_id)
    applied_ack = await ws.wait_for(
        lambda e: e.type is EnvelopeType.ACK
        and (e.payload.get("result") or {}).get("applied_version_id") == version_id
    )
    assert applied_ack.payload["ok"] is True

    await app.state.plane.wait_idle()
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        version = db.get(ConfigVersion, version_id)
        assignment = db.query(ConfigAssignment).filter_by(runtime_id=runtime_id).first()
        assert runtime.applied_version_id == version_id
        assert runtime.desired_version_id == version_id
        assert runtime.last_good_version_id == version_id
        assert runtime.effective_config_sha256 == effective_sha
        assert config_service.version_lifecycle(version) == "applied"
        assert assignment.reconcile_status == "in_sync"

    # 哈希不符 → NACK，不改变已应用版本
    await send(app, connection, 5, EnvelopeType.CONFIG_APPLIED,
               {"version_id": version_id, "sha256": "deadbeef"},
               runtime_id=runtime_id, correlation_id=version_id)
    nack = ws.find(EnvelopeType.NACK)[-1]
    assert nack.payload["error_code"] == "CONFIG_HASH_MISMATCH"


async def test_operation_dispatch_progress_and_idempotency(app) -> None:
    runtime_id, _ = await make_runtime(app)
    node_ws, node_conn = await connect(app, "node", "node-1")
    await hello(app, node_conn, node_ws, device_type="node", device_id="node-1")

    with app.state.session_factory() as db:
        operation, replayed = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id="node-1", operation_type="restart",
            idempotency_key="restart-key-1", requested_by=None,
            params={"grace_period_seconds": 1},
        )
        db.commit()
        operation_id = operation.id

    await app.state.plane.tick()
    command = await node_ws.wait_for(lambda e: e.type is EnvelopeType.NODE_OPERATION)
    assert command.payload["operation_id"] == operation_id
    assert command.expires_at is not None

    sequences = [1]
    await ack_command(app, node_conn, command, sequences=sequences, node_id="node-1")
    await app.state.plane.wait_idle()
    with app.state.session_factory() as db:
        assert db.get(Operation, operation_id).status == "accepted"

    phases = [
        ("draining", "running", "排空"),
        ("stopping", "running", "停止"),
        ("starting", "running", "启动"),
        ("health_checking", "running", "健康检查"),
        ("online", "succeeded", "已上线"),
    ]
    for index, (phase, status, message) in enumerate(phases, start=10):
        await send(
            app, node_conn, index, EnvelopeType.OPERATION_PROGRESS,
            {"operation_id": operation_id, "phase": phase, "status": status,
             "message": message},
            node_id="node-1", correlation_id=operation_id,
        )

    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        events = (
            db.query(OperationEvent)
            .filter(OperationEvent.operation_id == operation_id)
            .order_by(OperationEvent.sequence)
            .all()
        )
        assert operation.status == "succeeded"
        assert operation.phase == "online"
        assert operation.finished_at is not None
        phases_recorded = [event.phase for event in events]
        assert phases_recorded[:1] == ["queued"]
        for expected in ("draining", "stopping", "starting", "health_checking", "online"):
            assert expected in phases_recorded

    # 同一 Idempotency-Key 重放：返回同一 Operation，不再下发命令
    with app.state.session_factory() as db:
        again, replayed = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id="node-1", operation_type="restart",
            idempotency_key="restart-key-1", requested_by=None, params={},
        )
        db.commit()
        assert replayed is True
        assert again.id == operation_id
    sent_before = len(node_ws.sent)
    await app.state.plane.tick()
    await asyncio.sleep(0.05)
    assert len(node_ws.sent) == sent_before

    # 重复的进度消息（同一 message_id）→ 命中幂等缓存，不重复写事件
    dup = make_envelope(
        EnvelopeType.OPERATION_PROGRESS,
        payload={"operation_id": operation_id, "phase": "late", "status": "running"},
        node_id="node-1", correlation_id=operation_id, sequence=30,
    )
    await app.state.hub.handle_raw(node_conn, dup.wire())
    with app.state.session_factory() as db:
        count_after_first = db.query(OperationEvent).filter_by(
            operation_id=operation_id
        ).count()
    await app.state.hub.handle_raw(node_conn, dup.wire())
    with app.state.session_factory() as db:
        count_after_second = db.query(OperationEvent).filter_by(
            operation_id=operation_id
        ).count()
    assert count_after_first == count_after_second


async def test_operation_node_offline_is_unknown_then_reconcile(app) -> None:
    app.state.settings.control_max_attempts = 2
    runtime_id, _ = await make_runtime(app, name="rt-offline")
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id="node-1", operation_type="restart",
            idempotency_key="offline-key", requested_by=None, params={},
        )
        db.commit()
        operation_id = operation.id

    await app.state.plane.tick()
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation.status in {"unknown", "reconcile_required"}
        assert operation.status != "succeeded"
    await app.state.plane.tick()
    await app.state.plane.tick()
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation.status == "reconcile_required"
        assert operation.error_code == "RECONCILE_REQUIRED"


async def test_enrollment_token_replay_and_rotation(app) -> None:
    runtime_id, _ = await make_runtime(app, name="rt-enroll")
    with app.state.session_factory() as db:
        issued = runtime_service.issue_enrollment_token(
            db, device_type="runtime", target_id=runtime_id
        )
        db.commit()
        runtime_service.consume_enrollment_token(db, issued.raw_token, device_type="runtime")
        db.commit()
        with pytest.raises(Exception) as exc:
            runtime_service.consume_enrollment_token(
                db, issued.raw_token, device_type="runtime"
            )
        db.rollback()
    assert getattr(exc.value, "code", "") == "ENROLLMENT_CONSUMED"

    with app.state.session_factory() as db:
        first = runtime_service.issue_device_credential(
            db, device_type="runtime", device_id=runtime_id
        )
        db.commit()
        rotated = runtime_service.rotate_device_credential(
            db, raw_credential=first.raw_credential, device_type="runtime"
        )
        db.commit()
        assert rotated.raw_credential != first.raw_credential
        with pytest.raises(Exception):
            runtime_service.authenticate_device(
                db, first.raw_credential, device_type="runtime"
            )
        db.rollback()
        assert runtime_service.authenticate_device(
            db, rotated.raw_credential, device_type="runtime"
        ) == runtime_id
