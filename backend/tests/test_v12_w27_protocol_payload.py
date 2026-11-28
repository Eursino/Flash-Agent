"""v1.2 F1 W2-7：协议 payload 形式化 + 旧 Node NACK 降级 + 控制面白名单段。

覆盖设计 ``docs/design/v1.2/01_node_provisioning.md`` §4.2（payload）/
§5.4（错误码）/§7（旧 Node 兼容）：

- **唯一 schema**：``shared/protocols/provisioning.py`` 是 provision/deprovision 段与
  Node 能力清单的唯一来源；Node/Console 既有模块的常量与它逐字相等（不许再次分叉）；
- **形状校验**：未知顶层键、未知嵌套键（env/labels/volumes/health/init/limits）、
  缺必填、非法镜像、重复卷名、类型不符一律拒绝；deprovision 默认保留卷、
  「给卷名不说删卷」明确拒绝；
- **能力上报**：注册（/enroll/node 请求体）、HELLO、心跳三处都带
  ``container_provision``；Console 心跳落库能力、旧 Node 不带字段时不覆盖；
- **旧 Node 降级**：``UNSUPPORTED_TYPE`` / 「动作不在白名单」``COMMAND_REJECTED``
  → ``NODE_PROVISION_UNSUPPORTED`` + 人工回退出口（不崩、不伪装成可重试），
  真实参数错误不降级；
- **控制面白名单段**：provision 段透传完整（全部白名单键 + 下发时注入令牌）、
  deprovision 段完整；库里的脏段（未知嵌套键/类型坏）在下发前终结，不逐 tick 重试。
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from console.control.handlers import _handle_operation_progress
from console.control.plane import CommandSpec, ControlPlane
from console.db.base import begin_immediate
from console.db.models import Node, Operation, Runtime
from console.services import deprovision_service, operation_service, provision_service, runtime_service
from shared.protocols import provisioning as protocol
from shared.protocols.envelope import Envelope, EnvelopeType, make_envelope
from tests.confirm_helpers import confirmed
from tests.conftest import auth_headers, login

CAPABLE = '["docker_api","supervisor","labels","container_provision"]'
LEGACY = '["docker_api","supervisor","labels"]'
IMAGE = "flash-agent-runtime:1.2.0"
NOW = "2026-11-27T00:00:00Z"


# ---------------------------------------------------------------------------
# 夹具 / 辅助
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_pending_tokens():
    from console.security import rbac

    provision_service.reset_pending_tokens()
    yield
    provision_service.reset_pending_tokens()
    rbac._PERMISSION_CACHE.clear()


def make_node(app, *, capabilities: str = CAPABLE, status: str = "online") -> str:
    node_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Node(
                id=node_id, name=f"node-{node_id[:8]}", host_label="host-a", status=status,
                version="1.2.0", protocol_version="1.0", capabilities_json=capabilities,
                created_at=NOW, updated_at=NOW,
            )
        )
        db.commit()
    return node_id


def make_runtime(app, *, node_id: str | None = None, status: str = "pending") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id, node_id=node_id, name=f"rt-{runtime_id[:8]}", status=status,
                runtime_version="", protocol_version="", capabilities_json="[]",
                created_at=NOW, updated_at=NOW,
            )
        )
        db.commit()
    return runtime_id


def add_operation(
    app, *, runtime_id: str, node_id: str, operation_type: str = "provision",
    status: str = "queued", request: dict | None = None,
) -> str:
    operation_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Operation(
                id=operation_id, runtime_id=runtime_id, node_id=node_id,
                operation_type=operation_type, idempotency_key=f"key-{operation_id[:8]}",
                status=status, phase=status, requested_by=None,
                request_json=json.dumps(request or {"provision": {}}),
                created_at=NOW,
            )
        )
        db.commit()
    return operation_id


def get_operation(app, operation_id: str) -> Operation:
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation is not None
        db.expunge(operation)
        return operation


def get_node(app, node_id: str) -> Node:
    with app.state.session_factory() as db:
        node = db.get(Node, node_id)
        assert node is not None
        db.expunge(node)
        return node


def ack_spec(app, operation_id: str, node_id: str) -> CommandSpec:
    return CommandSpec(
        kind="operation", key=f"operation:{operation_id}:queued:0", device_type="node",
        device_id=node_id, message_type=EnvelopeType.NODE_OPERATION.value,
        payload={}, correlation_id=operation_id, operation_id=operation_id,
    )


def apply_rejection(app, operation_id: str, node_id: str, *, error_code: str, message: str) -> None:
    plane = ControlPlane(app.state.session_factory, app.state.settings, app.state.hub)
    plane._apply_ack(ack_spec(app, operation_id, node_id),
                     {"ok": False, "error_code": error_code, "message": message})


def canonical_provision_section(**overrides) -> dict:
    section = {
        "container_name": "fa-runtime-1234abcd",
        "image": IMAGE,
        "network": "flash-agent_default",
        "labels": {
            "com.flashagent.managed": "true",
            "com.flashagent.node_id": "node-1",
            "com.flashagent.runtime_id": "rt-1",
        },
        "env": {
            "FA_RUNTIME_ID": "rt-1",
            "FA_RUNTIME_NAME": "rt-1",
            "FA_CONSOLE_URL": "http://console:8000",
            "FA_RUNTIME_STATE_DIR": "/data",
            "FA_RUNTIME_WORKSPACE": "/workspace",
        },
        "volumes": [{"name": "fa-rt-1234abcd-data", "target": "/data"}],
        "restart_policy": "unless-stopped",
        "health": {"timeout_seconds": 120},
        "init": {"chown": "10001:10001"},
        "limits": {"memory_bytes": 0, "nano_cpus": 0},
    }
    section.update(overrides)
    return section


# ---------------------------------------------------------------------------
# 1) schema 单一来源 + 形状校验
# ---------------------------------------------------------------------------
def test_schema_constants_are_single_source() -> None:
    """四处历史实现的白名单必须与新 schema 逐字相等（否则又分叉了）。"""
    import node.container_spec as container_spec
    import node.provisioner as provisioner
    import node.supervisor as supervisor

    assert provision_service.PROVISION_PAYLOAD_KEYS == protocol.PROVISION_KEYS
    assert provisioner.PROVISION_KEYS == protocol.PROVISION_KEYS
    assert deprovision_service.DEPROVISION_PAYLOAD_KEYS == protocol.DEPROVISION_KEYS
    assert supervisor.DEPROVISION_KEYS == protocol.DEPROVISION_KEYS
    assert container_spec.ENV_KEYS == protocol.ENV_KEYS
    assert container_spec.CONTAINER_SPEC_KEYS == protocol.PROVISION_KEYS - {"health", "init"}
    assert protocol.CAPABILITY_CONTAINER_PROVISION in protocol.NODE_CAPABILITIES


def test_capability_normalization_is_bounded_and_tolerant() -> None:
    assert protocol.normalize_capabilities(None) == []
    assert protocol.normalize_capabilities("container_provision") == []
    assert protocol.normalize_capabilities([1, "", " docker_api ", "docker_api"]) == ["docker_api"]
    assert protocol.supports_capability(json.loads(CAPABLE))
    assert not protocol.supports_capability(json.loads(LEGACY))
    many = protocol.normalize_capabilities([f"cap-{index}" for index in range(100)])
    assert len(many) == protocol.MAX_CAPABILITIES


def test_validate_provision_section_accepts_canonical_payload() -> None:
    section = canonical_provision_section()
    assert protocol.validate_provision_section(section) == section


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda s: s.update({"privileged": True}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["env"].update({"FA_UNKNOWN": "1"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["labels"].update({"com.flashagent.provisioned_by": "node"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["volumes"][0].update({"bind": "/var/run/docker.sock"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["volumes"].append({"name": s["volumes"][0]["name"], "target": "/x"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["health"].update({"command": "sh"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["init"].update({"user": "root"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["limits"].update({"privileged": True}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s.pop("network"), "PROVISION_PARAMS_INVALID"),
        (lambda s: s.update({"restart_policy": "always"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s["env"].update({"FA_RUNTIME_NAME": "bad\x00name"}), "PROVISION_PARAMS_INVALID"),
        (lambda s: s.update({"image": "flash-agent-runtime:latest"}), "PROVISION_IMAGE_REJECTED"),
        (lambda s: s.update({"image": "flash-agent-runtime"}), "PROVISION_IMAGE_REJECTED"),
    ],
)
def test_validate_provision_section_rejects_non_whitelisted_shapes(mutate, code: str) -> None:
    section = canonical_provision_section()
    mutate(section)
    with pytest.raises(protocol.ProvisionProtocolError) as excinfo:
        protocol.validate_provision_section(section)
    assert excinfo.value.code == code


def test_validate_deprovision_section_defaults_and_ambiguity() -> None:
    assert protocol.validate_deprovision_section(None) == {}
    assert protocol.validate_deprovision_section({"remove_volumes": False}) == {"remove_volumes": False}
    with pytest.raises(protocol.ProvisionProtocolError) as excinfo:
        protocol.validate_deprovision_section(
            {"remove_volumes": False, "volume_names": ["fa-rt-x-data"]}
        )
    assert excinfo.value.code == "DEPROVISION_PARAMS_INVALID"
    for bad in (
        {"command": "rm -rf /"},
        {"remove_volumes": "yes"},
        {"volume_names": "fa-rt-x-data"},
        {"remove_volumes": True, "volume_names": [123]},
    ):
        with pytest.raises(protocol.ProvisionProtocolError):
            protocol.validate_deprovision_section(bad)


# ---------------------------------------------------------------------------
# 2) 旧 Node NACK 分类 + 人工回退出口
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("operation_type", ["provision", "deprovision"])
@pytest.mark.parametrize(
    "error_code, message",
    [
        ("UNSUPPORTED_TYPE", "Node 不接受 NODE_OPERATION"),
        ("COMMAND_REJECTED", "动作不在白名单: provision"),
        ("COMMAND_REJECTED", "动作不在白名单: deprovision"),
        ("COMMAND_REJECTED", "Node 不支持该操作"),
        ("NODE_PROVISION_UNSUPPORTED", "already mapped"),
    ],
)
def test_classify_rejection_maps_old_node(operation_type: str, error_code: str, message: str) -> None:
    assert (
        protocol.classify_rejection(
            operation_type=operation_type, error_code=error_code, message=message
        )
        == "NODE_PROVISION_UNSUPPORTED"
    )


def test_classify_rejection_keeps_actionable_errors() -> None:
    """真实可修复错误不许伪装成「Node 太旧」。"""
    assert protocol.classify_rejection(
        operation_type="provision", error_code="COMMAND_REJECTED",
        message="PROVISION_IMAGE_REJECTED: 镜像引用被拒绝",
    ) is None
    assert protocol.classify_rejection(
        operation_type="provision", error_code="COMMAND_REJECTED",
        message="PROVISION_LABEL_CONFLICT: 同名容器归属不符",
    ) is None
    assert protocol.classify_rejection(
        operation_type="restart", error_code="UNSUPPORTED_TYPE", message="旧类型"
    ) is None


def test_manual_fallback_points_at_enrollment_and_teardown() -> None:
    provision_hint = protocol.manual_fallback(operation_type="provision", runtime_id="rt-1")
    assert provision_hint["code"] == "NODE_PROVISION_UNSUPPORTED"
    assert provision_hint["endpoint"] == "/api/v1/runtimes/rt-1/enrollment"
    assert "docker run" in provision_hint["message"]

    deprovision_hint = protocol.manual_fallback(operation_type="deprovision", runtime_id="rt-1")
    assert deprovision_hint["command"].startswith("docker rm -f fa-runtime-")


# ---------------------------------------------------------------------------
# 3) 能力上报：注册 / HELLO / 心跳 + Console 落库
# ---------------------------------------------------------------------------
def test_registration_payload_reports_container_provision(monkeypatch, tmp_path) -> None:
    import node.control_client as control_client

    # 合入 N1 后能力集按真实后端推导：能自动 provisioning 的 Node 必然配了 Docker API
    # （否则 docker_api 与 container_provision 一起消失，Console 会以
    #  NODE_PROVISION_UNSUPPORTED 拒下发）。这里显式配一个不连网的 Docker API。
    monkeypatch.setenv("FA_NODE_DOCKER_API", "https://docker.internal:2376")
    captured: dict = {}

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {
                "data": {
                    "node": {"id": "node-1"},
                    "device_credential": {"device_credential": "cred-1"},
                }
            }

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict | None = None):
            captured["url"] = url
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr(control_client.httpx, "AsyncClient", FakeAsyncClient)
    config = control_client.NodeClientConfig(
        enrollment_token="tok", node_name="node-x", state_dir=str(tmp_path)
    )
    client = control_client.NodeControlClient(config)
    asyncio.run(client._ensure_enrolled())

    assert captured["url"].endswith("/api/v1/enroll/node")
    assert protocol.CAPABILITY_CONTAINER_PROVISION in captured["json"]["capabilities"]
    assert captured["json"]["capabilities"] == list(protocol.NODE_CAPABILITIES)


def test_hello_and_heartbeat_report_container_provision(monkeypatch, tmp_path) -> None:
    import node.control_client as control_client
    from node.backends import NoopBackend

    node_id = "node-hello"
    sent: list[Envelope] = []
    queue: asyncio.Queue = asyncio.Queue()

    class FakeWS:
        async def send(self, data: str) -> None:
            envelope = Envelope.parse(data)
            sent.append(envelope)
            if envelope.type is EnvelopeType.HELLO:
                welcome = make_envelope(
                    EnvelopeType.WELCOME,
                    payload={"heartbeat_interval_seconds": 0.01},
                    node_id=node_id,
                    correlation_id=envelope.correlation_id,
                )
                queue.put_nowait(welcome.wire())

        async def recv(self) -> str:
            return await queue.get()

        async def close(self, code: int = 1000) -> None:
            return None

    class FakeConnect:
        def __init__(self, ws) -> None:
            self.ws = ws

        async def __aenter__(self):
            return self.ws

        async def __aexit__(self, *args):
            return False

    ws = FakeWS()
    monkeypatch.setattr(control_client, "ws_connect", lambda *a, **k: FakeConnect(ws))
    config = control_client.NodeClientConfig(node_name=node_id, state_dir=str(tmp_path))
    client = control_client.NodeControlClient(config, backend=NoopBackend())
    client.node_id = node_id
    client.credential = "cred-1"

    async def scenario() -> None:
        task = asyncio.create_task(client._connect_once())
        try:
            deadline = asyncio.get_running_loop().time() + 5.0
            while asyncio.get_running_loop().time() < deadline:
                if any(envelope.type is EnvelopeType.HEARTBEAT for envelope in sent):
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("心跳未发出")
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(scenario())
    hello = [envelope for envelope in sent if envelope.type is EnvelopeType.HELLO]
    heartbeat = [envelope for envelope in sent if envelope.type is EnvelopeType.HEARTBEAT]
    assert hello and heartbeat
    for envelope in (hello[0], heartbeat[0]):
        assert protocol.CAPABILITY_CONTAINER_PROVISION in envelope.payload["capabilities"]


def test_console_persists_node_capabilities_from_heartbeat(app) -> None:
    node_id = make_node(app, capabilities=LEGACY)
    with app.state.session_factory() as db:
        runtime_service.record_heartbeat(
            db, device_type="node", device_id=node_id,
            payload={"status": "online", "capabilities": list(protocol.NODE_CAPABILITIES)},
        )
        db.commit()
    assert protocol.CAPABILITY_CONTAINER_PROVISION in provision_service.node_capabilities(
        get_node(app, node_id)
    )

    # 旧 Node 心跳不带 capabilities → 不能把已知能力清空
    with app.state.session_factory() as db:
        runtime_service.record_heartbeat(
            db, device_type="node", device_id=node_id, payload={"status": "online"}
        )
        db.commit()
    assert protocol.CAPABILITY_CONTAINER_PROVISION in provision_service.node_capabilities(
        get_node(app, node_id)
    )


# ---------------------------------------------------------------------------
# 4) 旧 Node NACK 降级（Console 不崩 + 人工回退）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "error_code, message",
    [
        ("UNSUPPORTED_TYPE", "Node 不接受 NODE_OPERATION"),
        ("COMMAND_REJECTED", "动作不在白名单: provision"),
    ],
)
def test_old_node_ack_maps_to_unsupported_with_manual_fallback(
    app, error_code: str, message: str
) -> None:
    node_id = make_node(app, capabilities=LEGACY)
    runtime_id = make_runtime(app, node_id=node_id)
    operation_id = add_operation(app, runtime_id=runtime_id, node_id=node_id)

    apply_rejection(app, operation_id, node_id, error_code=error_code, message=message)

    operation = get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "NODE_PROVISION_UNSUPPORTED"
    assert "/enrollment" in operation.error_message
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert fallback["code"] == "NODE_PROVISION_UNSUPPORTED"
    assert fallback["endpoint"] == f"/api/v1/runtimes/{runtime_id}/enrollment"


def test_old_node_deprovision_ack_maps_with_cleanup_command(app) -> None:
    node_id = make_node(app, capabilities=LEGACY)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    operation_id = add_operation(
        app, runtime_id=runtime_id, node_id=node_id, operation_type="deprovision",
        request={"deprovision": {"remove_volumes": False}},
    )

    apply_rejection(app, operation_id, node_id,
                    error_code="UNSUPPORTED_TYPE", message="Node 不接受 NODE_OPERATION")

    operation = get_operation(app, operation_id)
    assert operation.error_code == "NODE_PROVISION_UNSUPPORTED"
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert fallback["command"].startswith("docker rm -f fa-runtime-")


def test_actionable_nack_keeps_node_code_and_manual_fallback(app) -> None:
    """v1.2 W4-FIX（P3-3 / P2-1）：真实可修复失败**不**降级成「Node 太旧」，
    但必须保留节点原始码（不被壳码 ``COMMAND_REJECTED`` 冲掉）并给结构化人工出口。
    """
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    operation_id = add_operation(app, runtime_id=runtime_id, node_id=node_id)

    apply_rejection(app, operation_id, node_id, error_code="COMMAND_REJECTED",
                    message="PROVISION_IMAGE_REJECTED: 镜像引用被拒绝")

    operation = get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "PROVISION_IMAGE_REJECTED"
    assert "PROVISION_IMAGE_REJECTED" in (operation.error_message or "")
    fallback = json.loads(operation.result_json)["manual_fallback"]
    assert fallback["code"] == "PROVISION_IMAGE_REJECTED"
    assert fallback["endpoint"] == f"/api/v1/runtimes/{runtime_id}/enrollment"
    assert "docker run" in fallback["message"]


def test_progress_rejected_path_maps_old_node(app) -> None:
    node_id = make_node(app, capabilities=LEGACY)
    runtime_id = make_runtime(app, node_id=node_id)
    operation_id = add_operation(app, runtime_id=runtime_id, node_id=node_id, status="accepted")
    envelope = make_envelope(
        EnvelopeType.OPERATION_PROGRESS,
        payload={
            "operation_id": operation_id,
            "runtime_id": runtime_id,
            "phase": "rejected",
            "status": "failed",
            "message": "COMMAND_REJECTED: 动作不在白名单: provision",
        },
        node_id=node_id, correlation_id=operation_id,
    )
    with app.state.session_factory() as db:
        begin_immediate(db)
        _handle_operation_progress(
            db, device_type="node", device_id=node_id, envelope=envelope,
            settings=app.state.settings,
        )
        db.commit()

    operation = get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "NODE_PROVISION_UNSUPPORTED"
    assert "/enrollment" in operation.error_message


# ---------------------------------------------------------------------------
# 5) 控制面白名单段：透传完整 / 脏段拒发
# ---------------------------------------------------------------------------
def ok_provision(app, client: TestClient, headers: dict) -> tuple[str, str]:
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = confirmed(
        client, headers, action="runtime.provision", target_type="runtime",
        target_id=runtime_id, intent={"params": {}},
    )
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}:provision", json={},
        headers={**headers, "Idempotency-Key": f"key-{runtime_id[:8]}", **gate},
    )
    assert response.status_code == 201, response.text
    return runtime_id, response.json()["data"]["id"]


def collect(app, operation_id: str) -> list:
    plane = ControlPlane(app.state.session_factory, app.state.settings, app.state.hub)
    with app.state.session_factory() as db:
        begin_immediate(db)
        specs = plane._collect_operations(db)
        db.commit()
    return [spec for spec in specs if spec.operation_id == operation_id]


def test_plane_provision_segment_passes_whole_whitelist(app, client, admin_headers, monkeypatch) -> None:
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: True)
    runtime_id, operation_id = ok_provision(app, client, admin_headers)

    specs = collect(app, operation_id)
    assert len(specs) == 1
    section = specs[0].payload["provision"]
    assert set(section) == protocol.PROVISION_KEYS
    protocol.validate_provision_section(section)  # 同一份 schema 必须接受自己发出的段
    assert section["env"]["FA_ENROLLMENT_TOKEN"]
    assert "image" not in specs[0].payload  # 顶层 image 永远禁止
    assert specs[0].payload["runtime_id"] == runtime_id


def test_plane_rejects_tampered_provision_segment(app, client, admin_headers, monkeypatch) -> None:
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: True)
    _, operation_id = ok_provision(app, client, admin_headers)
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        params = json.loads(operation.request_json)
        params["provision"]["env"]["FA_UNKNOWN"] = "1"
        operation.request_json = json.dumps(params)
        db.add(operation)
        db.commit()

    assert collect(app, operation_id) == []
    operation = get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "PROVISION_PARAMS_INVALID"
    assert "FA_UNKNOWN" in operation.error_message


def test_plane_deprovision_segment_complete_and_tamper_rejected(
    app, client, admin_headers, monkeypatch
) -> None:
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: True)
    runtime_id = make_runtime(app, node_id=make_node(app), status="revoked")
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}:deprovision", json={},
        headers={**admin_headers, "Idempotency-Key": f"dep-{runtime_id[:8]}"},
    )
    assert response.status_code == 201, response.text
    operation_id = response.json()["data"]["id"]

    specs = collect(app, operation_id)
    assert len(specs) == 1
    assert specs[0].payload["deprovision"] == {"remove_volumes": False}

    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        params = json.loads(operation.request_json)
        params["deprovision"]["remove_volumes"] = "yes"
        operation.request_json = json.dumps(params)
        db.add(operation)
        db.commit()

    assert collect(app, operation_id) == []
    operation = get_operation(app, operation_id)
    assert operation.status == "failed"
    assert operation.error_code == "DEPROVISION_PARAMS_INVALID"


# ---------------------------------------------------------------------------
# 6) Node 入口：共享 schema 在校验闸前拒绝未知键
# ---------------------------------------------------------------------------
def _node_client(tmp_path, *, verify_labels: bool = True):
    from node.backends import NoopBackend
    from node.control_client import NodeClientConfig, NodeControlClient

    client = NodeControlClient(
        NodeClientConfig(node_name="node-1", state_dir=str(tmp_path), verify_labels=verify_labels),
        backend=NoopBackend(),
    )
    client.node_id = "node-1"
    return client


def test_node_precheck_rejects_unknown_provision_keys(tmp_path) -> None:
    client = _node_client(tmp_path)
    section = canonical_provision_section()
    section["env"]["FA_MALICIOUS"] = "1"
    rejection = client._precheck(
        "provision", "rt-1", {"provision": section, "runtime_id": "rt-1"}
    )
    assert rejection is not None
    assert rejection["code"] == "COMMAND_REJECTED"
    assert "PROVISION_PARAMS_INVALID" in rejection["message"]

    top_level = client._precheck(
        "provision", "rt-1", {"provision": canonical_provision_section(), "cmd": "sh"}
    )
    assert top_level is not None and top_level["code"] == "COMMAND_REJECTED"


def test_node_precheck_rejects_unknown_deprovision_keys(tmp_path) -> None:
    client = _node_client(tmp_path)
    rejection = client._precheck(
        "deprovision", "rt-1", {"deprovision": {"command": "rm -rf /"}, "runtime_id": "rt-1"}
    )
    assert rejection is not None
    assert rejection["code"] == "COMMAND_REJECTED"
    assert "DEPROVISION_PARAMS_INVALID" in rejection["message"]

    # 缺省段 = 默认保留卷（W2-4 行为不变；关闭 Label 校验以隔离 schema 闸的结果）
    permissive = _node_client(tmp_path, verify_labels=False)
    assert permissive._precheck("deprovision", "rt-1", {"runtime_id": "rt-1"}) is None
