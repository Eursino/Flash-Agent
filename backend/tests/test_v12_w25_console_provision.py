"""v1.2 F1 W2-5：Console 侧 provision_service + ``POST /runtimes/{id}:provision``。

覆盖本卡验收面（设计 ``docs/design/v1.2/01_node_provisioning.md`` §4.2/§4.3/§5.3/§5.4/§6.2）：

- **两步 provisioning（D5）**：``POST /runtimes`` 语义不变，``:provision`` 建 Operation + 下发；
- **幂等重放**：同 ``Idempotency-Key`` 返回同一 Operation，**不重复签发令牌/不重复审计**，
  且重放**不再要求**第二次二次确认（原凭据已 consume）；
- **二次确认（D8-1）**：无凭据 403 且零副作用；intent 被偷换 → 403；
- **错误码**：``NODE_PROVISION_UNSUPPORTED``（旧 Node）/ ``NODE_NOT_ONLINE`` / ``NODE_NOT_FOUND``
  / ``PROVISION_CAPACITY_EXCEEDED`` / ``PROVISION_IMAGE_REJECTED`` / ``PROVISION_PARAMS_INVALID``
  / ``OPERATION_IN_PROGRESS``；
- **越权**：viewer 403；scoped 运维只能操作范围内 Runtime；
- **审计**：``runtime.provision`` success/denied 都有 before/after，detail 只有 ``token_id``；
- **令牌**：明文只在进程内存，DB/审计/响应里 0 命中；控制面下发时注入 env；
  进程重启（内存丢失）后按设计 §5.3 重新签发；
- **向下兼容**：控制面下发的 provision 段必须被 Node 侧 ``normalize_provision_request`` 接受
  （直接用 Node 的纯校验函数，不用 mock 猜形状）。
"""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from console.db.base import begin_immediate
from console.db.models import AuditEvent, EnrollmentToken, Node, Operation, Runtime, User, UserRole, Role
from console.services import operation_service, provision_service
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols.roles import Permission, RoleCode
from console.security.passwords import hash_password
from tests.confirm_helpers import confirmed
from tests.conftest import auth_headers, login

CAPABLE = '["docker_api","supervisor","labels","container_provision"]'
LEGACY = '["docker_api","supervisor","labels"]'
IMAGE = "flash-agent-runtime:1.2.0"


@pytest.fixture(autouse=True)
def _reset_pending_tokens():
    from console.security import rbac

    provision_service.reset_pending_tokens()
    yield
    provision_service.reset_pending_tokens()
    # 角色权限缓存（``_perms_for``）会缓存被 monkeypatch 改过的集合，必须清掉。
    rbac._PERMISSION_CACHE.clear()


def hub_online(monkeypatch, app, *, online: bool = True) -> None:
    """控制面 hub 的在线判定（真实 ControlHub 没有 WSS 连接时恒 False）。"""
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: online)


def make_node(app, *, capabilities: str = CAPABLE, status: str = "online") -> str:
    node_id = str(uuid.uuid4())
    now = "2026-11-27T00:00:00Z"
    with app.state.session_factory() as db:
        db.add(
            Node(
                id=node_id,
                name=f"node-{node_id[:8]}",
                host_label="host-a",
                status=status,
                version="1.2.0",
                protocol_version="1.0",
                capabilities_json=capabilities,
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    return node_id


def make_runtime(app, *, node_id: str | None = None, name: str | None = None,
                 status: str = "pending") -> str:
    runtime_id = str(uuid.uuid4())
    now = "2026-11-27T00:00:00Z"
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=node_id,
                name=name or f"rt-{runtime_id[:8]}",
                status=status,
                runtime_version="",
                protocol_version="",
                capabilities_json="[]",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    return runtime_id


def provision(client: TestClient, headers: dict, runtime_id: str, *, body: dict | None = None,
              key: str | None = "provision-key-1", gate: dict | None = None):
    merged = dict(headers)
    if key is not None:
        merged["Idempotency-Key"] = key
    if gate:
        merged.update(gate)
    return client.post(
        f"/api/v1/runtimes/{runtime_id}:provision", json=body or {}, headers=merged
    )


def gate_for(client: TestClient, headers: dict, runtime_id: str, *, intent: dict | None = None) -> dict:
    return confirmed(
        client, headers, action="runtime.provision", target_type="runtime",
        target_id=runtime_id, intent=intent if intent is not None else {"params": {}},
    )


def ok_provision(app, client: TestClient, headers: dict, *, body: dict | None = None,
                 key: str = "provision-key-1", runtime_id: str | None = None):
    runtime_id = runtime_id or make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, headers, runtime_id)
    response = provision(client, headers, runtime_id, body=body, key=key, gate=gate)
    assert response.status_code == 201, response.text
    return runtime_id, response.json()["data"]


def audits(app, action: str = "runtime.provision") -> list[AuditEvent]:
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.created_at)
        ).all()
        for row in rows:
            db.expunge(row)
        return list(rows)


def operation_params(app, operation_id: str) -> dict:
    with app.state.session_factory() as db:
        return operation_service.request_params(db.get(Operation, operation_id))


# ---------------------------------------------------------------------------
# 1) 正常路径：Operation + 令牌 + 审计 + spec 形状
# ---------------------------------------------------------------------------
def test_provision_creates_queued_operation_with_node_payload(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id, data = ok_provision(app, client, admin_headers)

    assert data["operation_type"] == "provision"
    assert data["status"] == "queued"
    assert data["runtime_id"] == runtime_id
    params = operation_params(app, data["id"])

    runtime = None
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        node_id = runtime.node_id
        assert db.scalar(
            select(EnrollmentToken).where(EnrollmentToken.target_id == runtime_id)
        ) is not None

    spec = params["provision"]
    assert spec["container_name"] == enrollment_protocol.runtime_container_name(runtime_id)
    assert spec["image"] == app.state.settings.deployment_runtime_image
    assert spec["network"] == app.state.settings.deployment_network
    assert spec["labels"] == {
        "com.flashagent.managed": "true",
        "com.flashagent.node_id": node_id,
        "com.flashagent.runtime_id": runtime_id,
    }
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
    assert spec["volumes"] == [
        {"name": state_volume, "target": "/data"},
        {"name": workspace_volume, "target": "/workspace"},
    ]
    assert spec["env"]["FA_RUNTIME_ID"] == runtime_id
    assert spec["env"]["FA_CONSOLE_URL"] == app.state.settings.deployment_console_url
    # 令牌不下发进 request_json（只在内存 / 下发指令里）
    assert "FA_ENROLLMENT_TOKEN" not in spec["env"]
    assert params["token_id"], "Operation 参数必须记 token_id"
    assert params["provision"]["health"]["timeout_seconds"] == 120


def test_provision_audit_has_before_after_and_token_id_only(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    from console.services.audit_service import content_hash

    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    gate = confirmed(client, admin_headers, action="runtime.provision", target_type="runtime",
                     target_id=runtime_id, intent={"params": {}})
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    params = operation_params(app, data["id"])
    token_id = params["token_id"]
    container = params["provision"]["container_name"]
    image = params["provision"]["image"]

    rows = audits(app)
    assert len(rows) == 1
    row = rows[0]
    assert row.outcome == "success"
    assert row.target_id == runtime_id
    # SEC-005：前后态必须是**真实的业务快照**，不能只补个哈希占位
    assert row.before_sha256 == content_hash(
        {"status": "pending", "node_id": node_id, "container_created": False}
    )
    assert row.after_sha256 == content_hash(
        {
            "status": "pending",
            "node_id": node_id,
            "container_created": False,
            "container_name": container,
            "image": image,
            "operation_id": data["id"],
            "operation_status": "queued",
            "token_id": token_id,
        }
    )
    detail = json.loads(row.detail_json)
    assert detail["token_id"] == token_id
    assert detail["operation_id"] == data["id"]
    assert detail["confirmation"]["confirmation_id"]


def test_provision_requires_nodes_write_permission_in_addition_to_runtimes_write(
    app, client: TestClient, monkeypatch
) -> None:
    """设计 §6.2 双权限：只有 RUNTIMES_WRITE 不够（provisioning 是 Node 侧动作）。

    现有角色矩阵里 RUNTIME_ADMIN 同时具备两者，故这里显式摘掉 NODES_WRITE —— 否则
    「少了这条 require」在 API 上不可观测（变异体会存活）。
    """
    from console.security import rbac
    from shared.protocols import roles as roles_mod

    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)

    with app.state.session_factory() as db:
        role = db.scalar(select(Role).where(Role.code == RoleCode.RUNTIME_ADMIN.value))
        user = User(
            id=str(uuid.uuid4()), username="ops-nodes-write", display_name="运维",
            password_hash=hash_password("OpsPassw0rd!2026"), status="active",
            created_at="2026-11-27T00:00:00Z", updated_at="2026-11-27T00:00:00Z",
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id, scope_type="global", scope_id=""))
        db.commit()

    stripped = frozenset(
        permission
        for permission in roles_mod.ROLE_PERMISSIONS[RoleCode.RUNTIME_ADMIN]
        if permission is not Permission.NODES_WRITE
    )
    monkeypatch.setitem(roles_mod.ROLE_PERMISSIONS, RoleCode.RUNTIME_ADMIN, stripped)
    rbac._PERMISSION_CACHE.clear()

    csrf = login(client, "ops-nodes-write", "OpsPassw0rd!2026")
    headers = auth_headers(csrf)
    gate = confirmed(client, headers, action="runtime.provision", target_type="runtime",
                     target_id=runtime_id, intent={"params": {}})
    response = provision(client, headers, runtime_id, gate=gate)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "FORBIDDEN"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0


def test_provision_token_plaintext_never_persisted_or_returned(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id, data = ok_provision(app, client, admin_headers)
    pending = provision_service.pending_token(data["id"])
    assert pending is not None
    raw = pending.raw_token

    with app.state.session_factory() as db:
        operation = db.get(Operation, data["id"])
        assert raw not in (operation.request_json or "")
        token_row = db.scalar(
            select(EnrollmentToken).where(EnrollmentToken.id == pending.token_id)
        )
        assert token_row is not None and token_row.token_hash != raw
        audit_rows = db.scalars(select(AuditEvent)).all()
        assert all(raw not in (row.detail_json or "") for row in audit_rows)

    body = json.dumps(data)
    assert raw not in body


def test_provision_spec_matches_manual_deployment_naming() -> None:
    """容器名/卷名与人工部署命令同源（否则「自动→人工接手」会看到两套空卷）。"""
    runtime_id = str(uuid.uuid4())
    state, workspace = enrollment_protocol.runtime_volume_names(runtime_id)
    command = enrollment_protocol.runtime_deployment_command(
        runtime_id=runtime_id, runtime_name="rt", enrollment_token="token",
        console_url="http://console:8000", image=IMAGE, network="flash-agent_default",
    )
    assert enrollment_protocol.runtime_container_name(runtime_id) in command.command
    assert state in command.command and workspace in command.command


# ---------------------------------------------------------------------------
# 2) 幂等：重放返回同一 Operation，不重复签发/审计，且不需要第二次确认
# ---------------------------------------------------------------------------
def test_provision_replay_returns_same_operation_without_new_side_effects(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    headers = admin_headers
    gate = gate_for(client, headers, runtime_id)

    first = provision(client, headers, runtime_id, gate=gate)
    assert first.status_code == 201, first.text
    # 同一 Key 重放：不再带确认凭据（原凭据已 consume）也必须成功
    replay = provision(client, headers, runtime_id)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == first.json()["data"]["id"]

    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 1
        assert db.scalar(
            select(EnrollmentToken).where(EnrollmentToken.target_id == runtime_id)
        ) is not None
        tokens = db.query(EnrollmentToken).filter(EnrollmentToken.target_id == runtime_id).count()
        assert tokens == 1, "重放不得重复签发注册令牌"
    assert len(audits(app)) == 1, "重放不得重复写 runtime.provision 审计"


def test_provision_replay_with_different_runtime_is_409(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    first_id = make_runtime(app, node_id=node_id)
    other_id = make_runtime(app, node_id=node_id)
    gate = gate_for(client, admin_headers, first_id)
    assert provision(client, admin_headers, first_id, gate=gate).status_code == 201

    reused = provision(client, admin_headers, other_id, key="provision-key-1")
    assert reused.status_code == 409, reused.text
    assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_provision_idempotency_key_can_come_from_body(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(
        client, admin_headers, runtime_id, body={"idempotency_key": "body-key-1"},
        key=None, gate=gate,
    )
    assert response.status_code == 201, response.text
    replay = provision(client, admin_headers, runtime_id, body={"idempotency_key": "body-key-1"},
                       key=None)
    assert replay.status_code == 200
    assert replay.json()["data"]["id"] == response.json()["data"]["id"]


def test_provision_requires_idempotency_key(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, key=None, gate=gate)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0


def test_provision_header_body_key_mismatch_is_400(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(
        client, admin_headers, runtime_id, body={"idempotency_key": "other-key"},
        key="header-key", gate=gate,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_MISMATCH"


# ---------------------------------------------------------------------------
# 3) 二次确认（D8-1）
# ---------------------------------------------------------------------------
def test_provision_without_confirmation_is_rejected_without_side_effects(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = provision(client, admin_headers, runtime_id)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0, "被拒绝的请求不得落 Operation"
        assert db.query(EnrollmentToken).count() == 0, "被拒绝的请求不得签发令牌"


def test_provision_confirmation_intent_must_match(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id,
                    intent={"params": {"image": "flash-agent-runtime:1.0.0"}})
    response = provision(client, admin_headers, runtime_id,
                         body={"image": "flash-agent-runtime:1.2.0"}, gate=gate)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "CONFIRMATION_INTENT_MISMATCH"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0


# ---------------------------------------------------------------------------
# 4) 错误码
# ---------------------------------------------------------------------------
def test_provision_unknown_body_key_is_400(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id,
                         body={"privileged": True, "network": "host"}, gate=gate)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "PROVISION_PARAMS_INVALID"
    assert error["details"]["unknown"] == ["network", "privileged"]
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0


@pytest.mark.parametrize("image", ["flash-agent-runtime:latest", "flash-agent-runtime", "bad image!"])
def test_provision_rejects_invalid_image(
    app, client: TestClient, admin_headers, monkeypatch, image: str
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id, intent={"params": {"image": image}})
    response = provision(client, admin_headers, runtime_id, body={"image": image}, gate=gate)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "PROVISION_IMAGE_REJECTED"


def test_provision_timeout_out_of_range_is_400(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id, intent={"params": {"timeout_seconds": 601}})
    response = provision(client, admin_headers, runtime_id,
                         body={"timeout_seconds": 601}, gate=gate)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "PROVISION_PARAMS_INVALID"


def test_provision_legacy_node_is_unsupported_and_audited(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app, capabilities=LEGACY))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "NODE_PROVISION_UNSUPPORTED"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0
        assert db.query(EnrollmentToken).count() == 0
    rows = audits(app)
    assert rows and rows[-1].outcome == "denied"
    assert rows[-1].before_sha256 and rows[-1].after_sha256
    assert json.loads(rows[-1].detail_json)["code"] == "NODE_PROVISION_UNSUPPORTED"


def test_provision_offline_node_is_400(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app, status="offline"))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "NODE_NOT_ONLINE"


def test_provision_disconnected_hub_is_400(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app, online=False)
    runtime_id = make_runtime(app, node_id=make_node(app))
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "NODE_NOT_ONLINE"


def test_provision_runtime_without_node_is_400(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=None)
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "NODE_NOT_FOUND"


def test_provision_capacity_exceeded_is_409(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    for index in range(app.state.settings.node_default_capacity):
        make_runtime(app, node_id=node_id, name=f"occupied-{index}")
    runtime_id = make_runtime(app, node_id=node_id, name="the-new-one")
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PROVISION_CAPACITY_EXCEEDED"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0


def test_provision_capacity_ignores_revoked_runtimes(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    for index in range(app.state.settings.node_default_capacity):
        make_runtime(app, node_id=node_id, name=f"revoked-{index}", status="revoked")
    runtime_id = make_runtime(app, node_id=node_id, name="fresh")
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 201, response.text


def test_provision_blocked_by_open_operation(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="provision",
            idempotency_key="already-running", requested_by=None, params={},
        )
        db.commit()
        existing_id = operation.id
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "OPERATION_IN_PROGRESS"
    assert response.json()["error"]["details"]["operation_id"] == existing_id


def test_provision_allowed_after_reconcile_required(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """对账态是**人工出口**：若也阻塞，卡住的 Runtime 将没有任何 API 能重试上线。"""
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="provision",
            idempotency_key="stuck", requested_by=None, params={},
        )
        operation_service.mark_unknown(db, operation, "Node 断连")
        operation_service.mark_reconcile_required(db, operation, "Node 长期离线")
        db.commit()
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 201, response.text


def test_provision_unknown_runtime_is_404(app, client: TestClient, admin_headers) -> None:
    response = provision(client, admin_headers, str(uuid.uuid4()),
                         gate={"X-Confirmation-Id": "x", "X-Confirm-Token": "y"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RUNTIME_NOT_FOUND"


def test_provision_revoked_runtime_is_409(app, client: TestClient, admin_headers, monkeypatch) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app), status="revoked")
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "RUNTIME_REVOKED"


# ---------------------------------------------------------------------------
# 5) 越权
# ---------------------------------------------------------------------------
def test_provision_viewer_is_forbidden_without_leaking_target(
    app, client: TestClient, viewer_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    response = provision(client, viewer_headers, runtime_id)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "FORBIDDEN"
    body = json.dumps(response.json())
    assert node_id not in body
    assert IMAGE not in body
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0


def test_provision_scoped_operator_cannot_provision_outside_scope(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    owned = make_runtime(app, node_id=make_node(app))
    outside = make_runtime(app, node_id=make_node(app))
    with app.state.session_factory() as db:
        role = db.scalar(select(Role).where(Role.code == RoleCode.RUNTIME_ADMIN.value))
        user = User(
            id=str(uuid.uuid4()), username="ops-w25", display_name="运维",
            password_hash=hash_password("OpsPassw0rd!2026"), status="active",
            created_at="2026-11-27T00:00:00Z", updated_at="2026-11-27T00:00:00Z",
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id, scope_type="runtime", scope_id=owned))
        db.commit()
    csrf = login(client, "ops-w25", "OpsPassw0rd!2026")
    headers = auth_headers(csrf)

    deny = provision(client, headers, outside, key="scoped-outside")
    assert deny.status_code == 403, deny.text
    assert deny.json()["error"]["code"] == "FORBIDDEN"
    # 不泄漏目标细节：错误体只有权限语义，不含 Node/镜像/Runtime 名
    deny_body = json.dumps(deny.json())
    with app.state.session_factory() as db:
        outside_node = db.get(Runtime, outside).node_id
    assert outside_node not in deny_body
    assert "occupied" not in deny_body and IMAGE not in deny_body

    gate = confirmed(client, headers, action="runtime.provision", target_type="runtime",
                     target_id=owned, intent={"params": {}})
    allowed = provision(client, headers, owned, key="scoped-owned", gate=gate)
    assert allowed.status_code == 201, allowed.text


# ---------------------------------------------------------------------------
# 6) 控制面下发（plane 白名单 + 令牌注入 + 重启重签）
# ---------------------------------------------------------------------------
def dispatch(app, operation_id: str) -> dict:
    """真实下发路径：``ControlPlane._collect_operations``（不 mock payload 组装）。"""
    from console.control.plane import ControlPlane

    plane = ControlPlane(app.state.session_factory, app.state.settings, app.state.hub)
    with app.state.session_factory() as db:
        begin_immediate(db)
        specs = plane._collect_operations(db)
        db.commit()
    matched = [spec for spec in specs if spec.operation_id == operation_id]
    assert len(matched) == 1, f"该 Operation 应恰好下发一次，实际 {len(matched)}"
    return matched[0].payload


def test_plane_payload_injects_token_and_only_whitelisted_keys(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id, data = ok_provision(app, client, admin_headers)
    pending = provision_service.pending_token(data["id"])
    assert pending is not None

    payload = dispatch(app, data["id"])
    assert payload["operation_type"] == "provision"
    assert payload["runtime_id"] == runtime_id
    section = payload["provision"]
    assert set(section) <= provision_service.PROVISION_PAYLOAD_KEYS
    assert section["env"]["FA_ENROLLMENT_TOKEN"] == pending.raw_token
    # Node 侧硬禁顶层 image：镜像只能在 provision.image 里
    assert "image" not in payload
    assert section["image"] == app.state.settings.deployment_runtime_image


def test_plane_payload_drops_unknown_provision_keys(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    _, data = ok_provision(app, client, admin_headers)
    with app.state.session_factory() as db:
        operation = db.get(Operation, data["id"])
        params = json.loads(operation.request_json)
        params["provision"]["privileged"] = True
        params["provision"]["binds"] = ["/var/run/docker.sock:/var/run/docker.sock"]
        params["privileged"] = True
        operation.request_json = json.dumps(params)
        db.add(operation)
        db.commit()

    payload = dispatch(app, data["id"])
    assert "privileged" not in payload
    assert "privileged" not in payload["provision"]
    assert "binds" not in payload["provision"]


def test_plane_reissues_token_after_console_restart(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id, data = ok_provision(app, client, admin_headers)
    first_id = operation_params(app, data["id"])["token_id"]

    provision_service.reset_pending_tokens()  # 模拟 Console 进程重启（内存令牌表丢失）
    payload = dispatch(app, data["id"])
    new_token = payload["provision"]["env"]["FA_ENROLLMENT_TOKEN"]
    assert new_token
    second_id = operation_params(app, data["id"])["token_id"]
    assert second_id != first_id, "重新签发必须回写新的 token_id"
    with app.state.session_factory() as db:
        row = db.scalar(select(EnrollmentToken).where(EnrollmentToken.id == second_id))
        assert row is not None and row.target_id == runtime_id
    reissue = audits(app, "runtime.provision.token_reissue")
    assert reissue and reissue[-1].before_sha256 and reissue[-1].after_sha256
    assert new_token not in (reissue[-1].detail_json or "")


# ---------------------------------------------------------------------------
# 7) 与 Node 侧的真实契约（不猜形状）
# ---------------------------------------------------------------------------
def _node_accepts(section: dict, node_id: str, runtime_id: str):
    from node.container_spec import ProvisionPolicy
    from node.provisioner import normalize_provision_request

    policy = ProvisionPolicy(allowed_image_prefixes=("flash-agent-runtime",))
    return normalize_provision_request(
        section, policy=policy, node_id=node_id, runtime_id=runtime_id
    )


def test_console_payload_is_accepted_by_node_provisioner(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    gate = gate_for(client, admin_headers, runtime_id)
    response = provision(client, admin_headers, runtime_id, gate=gate)
    assert response.status_code == 201, response.text
    payload = dispatch(app, response.json()["data"]["id"])

    request = _node_accepts(payload["provision"], node_id, runtime_id)
    assert request.spec.container_name == enrollment_protocol.runtime_container_name(runtime_id)
    assert request.spec.image == app.state.settings.deployment_runtime_image
    assert [target for _, target in request.spec.volumes] == ["/data", "/workspace"]
    assert request.health_url.endswith("/health")
    assert request.init_owner == "10001:10001"


def test_console_labels_equal_node_expected_labels() -> None:
    from node.ownership import expected_labels

    runtime_id = str(uuid.uuid4())
    node_id = str(uuid.uuid4())
    assert provision_service.container_labels(node_id, runtime_id) == expected_labels(
        node_id, runtime_id
    )


def test_node_rejects_payload_when_console_whitelist_regresses(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """证伪：如果 Console 把未知键透传下去，Node 会 fail-closed 拒绝（双端防线都在）。"""
    from node.container_spec import ProvisionPolicy, ProvisionRejected
    from node.provisioner import normalize_provision_request

    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_provision_request(
            {
                "container_name": "fa-runtime-abc12345",
                "image": IMAGE,
                "network": "flash-agent_default",
                "labels": {
                    "com.flashagent.managed": "true",
                    "com.flashagent.node_id": "n1",
                    "com.flashagent.runtime_id": "r1",
                },
                "env": {},
                "volumes": [],
                "restart_policy": "unless-stopped",
                "privileged": True,
            },
            policy=ProvisionPolicy(allowed_image_prefixes=("flash-agent-runtime",)),
            node_id="n1",
            runtime_id="r1",
        )
    assert excinfo.value.code == "PROVISION_PARAMS_INVALID"


def test_operation_detail_never_contains_plaintext_token(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    _, data = ok_provision(app, client, admin_headers)
    pending = provision_service.pending_token(data["id"])
    detail = client.get(f"/api/v1/operations/{data['id']}", headers=admin_headers)
    assert detail.status_code == 200
    assert pending.raw_token not in json.dumps(detail.json())
    assert detail.json()["data"]["operation_type"] == "provision"


def test_node_progress_marks_provision_succeeded(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """Node 的最终 OPERATION_PROGRESS 必须能把 provision Operation 收敛到终态。

    下发（本卡）与执行（W2-3 阶段编排）之间没有别的状态机：Node 报
    ``phase=completed/status=succeeded`` 就该落 ``succeeded``，否则控制面永远重投。
    """
    from console.control import handlers
    from shared.protocols.envelope import Envelope, EnvelopeType

    hub_online(monkeypatch, app)
    _, data = ok_provision(app, client, admin_headers)
    with app.state.session_factory() as db:
        operation = db.get(Operation, data["id"])
        node_id = operation.node_id
        handlers._handle_operation_progress(
            db,
            device_type="node",
            device_id=node_id,
            envelope=Envelope(
                type=EnvelopeType.OPERATION_PROGRESS,
                payload={
                    "operation_id": operation.id,
                    "runtime_id": operation.runtime_id,
                    "phase": "completed",
                    "status": "succeeded",
                    "message": "ok",
                },
            ),
            settings=app.state.settings,
        )
        db.commit()
    detail = client.get(f"/api/v1/operations/{data['id']}", headers=admin_headers)
    assert detail.status_code == 200
    body = detail.json()["data"]
    assert body["status"] == "succeeded"
    assert body["phase"] == "completed"
    assert body["finished_at"]
