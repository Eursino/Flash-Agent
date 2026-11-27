"""v1.2 F1 W2-6：deprovision 集成 + ``:purge`` 容器闸 + 人工回退命令。

覆盖设计 ``docs/design/v1.2/01_node_provisioning.md`` §4.2（deprovision payload）/
§5.2（状态）/§5.4（错误码）/§6.3（deprovision 与 purge 的孤儿容器约束）与需求 D8
（purge 二次确认 + 卷默认保留）：

- **卷默认保留**：``remove_volumes`` 缺省 ``False``，``request_json`` 里不出现任何卷名；
  给卷名却不说删卷 → 400（不做隐含推导）；
- **删卷双闸**：``remove_volumes=true`` 必须显式 ``volume_names``（只允许本 Runtime
  派生卷名）+ ``X-Confirmation-Id`` / ``X-Confirm-Token``（摘要绑定卷集合）；
- **生命周期顺序**：``online``/``degraded`` → 409 ``RUNTIME_NOT_REVOKED``；
- **人工回退**：无 Node / 离线 / 旧 Node 的拒绝详情带 ``manual_command``；人工部署命令
  仍可签发（不因 provisioning 引入而失效）；
- **purge 集成（D8-2）**：受管容器可能仍在 → 409 ``RUNTIME_CONTAINER_PRESENT``；
  ``force=true`` 需 system_admin + 二次确认 + 独立审计 ``runtime.purge_force``；
- **双端契约**：Console 组装的 ``deprovision`` 段直接喂 Node ``Supervisor.execute``
  （真实校验 + NoopBackend 执行），不猜形状。
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from console.db.base import begin_immediate
from console.db.models import AuditEvent, Node, Operation, Role, Runtime, User, UserRole
from console.security.passwords import hash_password
from console.services import deprovision_service, operation_service
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols.roles import RoleCode
from tests.confirm_helpers import confirmed
from tests.conftest import auth_headers, login

CAPABLE = '["docker_api","supervisor","labels","container_provision"]'
LEGACY = '["docker_api","supervisor","labels"]'
OWNER_PASSWORD = "OwnerPassw0rd!2026"


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_caches():
    from console.security import rbac

    yield
    rbac._PERMISSION_CACHE.clear()


def hub_online(monkeypatch, app, *, online: bool = True) -> None:
    monkeypatch.setattr(app.state.hub, "is_online", lambda kind, device_id: online)


def make_node(app, *, capabilities: str = CAPABLE, status: str = "online") -> str:
    node_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Node(
                id=node_id, name=f"node-{node_id[:8]}", host_label="host-a", status=status,
                version="1.2.0", protocol_version="1.0", capabilities_json=capabilities,
                created_at="2026-11-27T00:00:00Z", updated_at="2026-11-27T00:00:00Z",
            )
        )
        db.commit()
    return node_id


def make_runtime(app, *, node_id: str | None = None, status: str = "revoked") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id, node_id=node_id, name=f"rt-{runtime_id[:8]}", status=status,
                runtime_version="", protocol_version="", capabilities_json="[]",
                created_at="2026-11-27T00:00:00Z", updated_at="2026-11-27T00:00:00Z",
            )
        )
        db.commit()
    return runtime_id


def add_operation(
    app,
    *,
    runtime_id: str,
    node_id: str | None = None,
    operation_type: str = "provision",
    status: str = "succeeded",
    created_at: str = "2026-11-27T01:00:00Z",
) -> str:
    """直接落一行操作（模拟「曾经 provisioning 过」的账本证据）。"""
    operation_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Operation(
                id=operation_id, runtime_id=runtime_id, node_id=node_id,
                operation_type=operation_type, idempotency_key=f"ledger-{operation_id[:8]}",
                status=status, phase=status, requested_by=None,
                request_json=json.dumps(
                    {"deprovision": {"remove_volumes": False}}
                    if operation_type == "deprovision" else {"provision": {}}
                ),
                created_at=created_at,
            )
        )
        db.commit()
    return operation_id


def make_user_with_role(app, role_code: RoleCode, username: str) -> dict[str, str]:
    """建一个只有指定角色（global scope）的用户并返回登录头。"""
    with app.state.session_factory() as db:
        role = db.scalar(select(Role).where(Role.code == role_code.value))
        user = User(
            id=str(uuid.uuid4()), username=username, display_name=username,
            password_hash=hash_password(OWNER_PASSWORD), status="active",
            created_at="2026-11-27T00:00:00Z", updated_at="2026-11-27T00:00:00Z",
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id, scope_type="global", scope_id=""))
        db.commit()
    return user.id


def deprovision(client: TestClient, headers: dict, runtime_id: str, *, body: dict | None = None,
                key: str | None = "deprovision-key-1", gate: dict | None = None):
    merged = dict(headers)
    if key is not None:
        merged["Idempotency-Key"] = key
    if gate:
        merged.update(gate)
    return client.post(
        f"/api/v1/runtimes/{runtime_id}:deprovision", json=body or {}, headers=merged
    )


def gate_for(client: TestClient, headers: dict, runtime_id: str, *, intent: dict) -> dict:
    return confirmed(
        client, headers, action="runtime.deprovision", target_type="runtime",
        target_id=runtime_id, intent=intent,
    )


def purge(client: TestClient, headers: dict, runtime_id: str, *, force: bool = False,
          gate: dict | None = None):
    merged = dict(headers)
    if gate:
        merged.update(gate)
    suffix = "?force=true" if force else ""
    return client.post(f"/api/v1/runtimes/{runtime_id}:purge{suffix}", headers=merged)


def purge_gate_for(client: TestClient, headers: dict, runtime_id: str, *, presence: str,
                   container_name: str) -> dict:
    return confirmed(
        client, headers, action="runtime.purge_force", target_type="runtime",
        target_id=runtime_id,
        intent={"force": True, "container_presence": presence, "container_name": container_name},
    )


def audits(app, action: str) -> list[AuditEvent]:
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


def operations_of(app, runtime_id: str) -> list[Operation]:
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(Operation).where(Operation.runtime_id == runtime_id)
        ).all()
        for row in rows:
            db.expunge(row)
        return list(rows)


def dispatch(app, operation_id: str) -> dict:
    """真实下发路径：``ControlPlane._collect_operations``。"""
    from console.control.plane import ControlPlane

    plane = ControlPlane(app.state.session_factory, app.state.settings, app.state.hub)
    with app.state.session_factory() as db:
        begin_immediate(db)
        specs = plane._collect_operations(db)
        db.commit()
    matched = [spec for spec in specs if spec.operation_id == operation_id]
    assert len(matched) == 1, f"该 Operation 应恰好下发一次，实际 {len(matched)}"
    return matched[0].payload


# ---------------------------------------------------------------------------
# 1) 正常路径：容器清理 + 卷默认保留（D8）
# ---------------------------------------------------------------------------
def test_deprovision_default_keeps_volumes_and_creates_operation(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)

    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["operation_type"] == "deprovision"
    assert data["status"] == "queued"
    assert data["runtime_id"] == runtime_id
    assert data["node_id"] == node_id

    params = operation_params(app, data["id"])
    # D8：默认保留卷 —— 段里连卷名字段都不出现（不给「顺手删卷」留口子）。
    assert params["deprovision"] == {"remove_volumes": False}


def test_deprovision_provisioned_runtime_sends_fixed_container_name(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """有 provisioning 证据时下发固定容器名；人工部署（无账本）则不猜名字。"""
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded")

    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 201, response.text
    params = operation_params(app, response.json()["data"]["id"])
    assert params["deprovision"]["container_name"] == enrollment_protocol.runtime_container_name(
        runtime_id
    )


def test_deprovision_audit_has_real_before_after_snapshots(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    from console.services.audit_service import content_hash

    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")

    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 201, response.text
    data = response.json()["data"]

    rows = audits(app, "runtime.deprovision")
    assert len(rows) == 1
    row = rows[0]
    assert row.outcome == "success"
    assert row.target_id == runtime_id
    assert row.before_sha256 == content_hash(
        {"status": "revoked", "node_id": node_id, "container_removed": False,
         "container_presence": "never_provisioned"}
    )
    assert row.after_sha256 == content_hash(
        {"status": "revoked", "node_id": node_id, "container_removed": False,
         "operation_id": data["id"], "operation_status": "queued",
         "container_name": None, "remove_volumes": False, "volume_names": []}
    )
    detail = json.loads(row.detail_json)
    assert detail["operation_id"] == data["id"]
    assert detail["remove_volumes"] is False
    assert detail["volume_names"] == []


# ---------------------------------------------------------------------------
# 2) 幂等 / 请求键
# ---------------------------------------------------------------------------
def test_deprovision_idempotent_replay_returns_same_operation(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))

    first = deprovision(client, admin_headers, runtime_id, key="same-key")
    assert first.status_code == 201, first.text
    second = deprovision(client, admin_headers, runtime_id, key="same-key")
    assert second.status_code == 200, second.text
    assert second.json()["data"]["id"] == first.json()["data"]["id"]
    # 重放不产生第二条 Operation，也不重复审计
    assert len([op for op in operations_of(app, runtime_id) if op.operation_type == "deprovision"]) == 1
    assert len(audits(app, "runtime.deprovision")) == 1


def test_idempotent_replay_of_volume_deletion_needs_no_second_confirmation(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """重放不是新执行：原确认凭据已被 consume，再要一次确认会让幂等形同虚设。"""
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
    intent = {"remove_volumes": True, "volume_names": [state_volume, workspace_volume]}
    gate = gate_for(client, admin_headers, runtime_id, intent=intent)
    first = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume, workspace_volume]},
        key="replay-volumes", gate=gate,
    )
    assert first.status_code == 201, first.text

    replay = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume, workspace_volume]},
        key="replay-volumes",
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == first.json()["data"]["id"]


def test_deprovision_idempotency_key_conflict_across_runtimes(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    first = make_runtime(app, node_id=node_id)
    second = make_runtime(app, node_id=node_id)
    assert deprovision(client, admin_headers, first, key="shared").status_code == 201
    conflict = deprovision(client, admin_headers, second, key="shared")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_deprovision_requires_idempotency_key(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = client.post(f"/api/v1/runtimes/{runtime_id}:deprovision", json={},
                           headers=admin_headers)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_deprovision_header_and_body_key_must_agree(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    merged = dict(admin_headers)
    merged["Idempotency-Key"] = "header-key"
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}:deprovision",
        json={"idempotency_key": "body-key"}, headers=merged,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_MISMATCH"


# ---------------------------------------------------------------------------
# 3) D8：卷默认保留 / 显式删卷（参数面）
# ---------------------------------------------------------------------------
def test_remove_volumes_requires_explicit_volume_names(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = deprovision(client, admin_headers, runtime_id, body={"remove_volumes": True})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DEPROVISION_PARAMS_INVALID"
    assert operations_of(app, runtime_id) == []


def test_volume_names_without_remove_volumes_is_rejected(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """卷默认保留：给了卷名却没说删卷 = 语义歧义，明确拒绝而不是猜（D8）。"""
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, _ = enrollment_protocol.runtime_volume_names(runtime_id)
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": False, "volume_names": [state_volume]},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DEPROVISION_PARAMS_INVALID"


def test_volume_names_must_belong_to_this_runtime(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """不能把 Console 当「删任意卷」的原语（别的 Runtime / 系统卷一律拒）。"""
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    other_runtime = str(uuid.uuid4())
    foreign_volume, _ = enrollment_protocol.runtime_volume_names(other_runtime)
    gate = gate_for(client, admin_headers, runtime_id,
                    intent={"remove_volumes": True, "volume_names": [foreign_volume]})
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [foreign_volume]}, gate=gate,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DEPROVISION_VOLUME_NOT_OWNED"
    assert operations_of(app, runtime_id) == []


@pytest.mark.parametrize(
    "body",
    [
        {"force": True},                                   # 未知键
        {"remove_volumes": "yes"},                         # 非布尔
        {"volume_names": "fa-rt-x-data"},                  # 非数组
        {"remove_volumes": True, "volume_names": [123]},   # 非字符串元素
    ],
)
def test_deprovision_rejects_malformed_body(
    app, client: TestClient, admin_headers, monkeypatch, body: dict
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = deprovision(client, admin_headers, runtime_id, body=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DEPROVISION_PARAMS_INVALID"


def test_duplicate_volume_names_are_deduplicated(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, _ = enrollment_protocol.runtime_volume_names(runtime_id)
    gate = gate_for(client, admin_headers, runtime_id,
                    intent={"remove_volumes": True, "volume_names": [state_volume]})
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume, state_volume]}, gate=gate,
    )
    assert response.status_code == 201, response.text
    params = operation_params(app, response.json()["data"]["id"])
    assert params["deprovision"] == {"remove_volumes": True, "volume_names": [state_volume]}


# ---------------------------------------------------------------------------
# 4) D8：删卷二次确认
# ---------------------------------------------------------------------------
def test_remove_volumes_requires_confirmation(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, _ = enrollment_protocol.runtime_volume_names(runtime_id)
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume]},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    # 零副作用：没有 Operation、没有 success 审计
    assert operations_of(app, runtime_id) == []
    assert [row for row in audits(app, "runtime.deprovision") if row.outcome == "success"] == []


def test_remove_volumes_with_confirmation_succeeds_and_consumes_gate(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
    intent = {"remove_volumes": True, "volume_names": [state_volume, workspace_volume]}
    gate = gate_for(client, admin_headers, runtime_id, intent=intent)
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume, workspace_volume]},
        gate=gate,
    )
    assert response.status_code == 201, response.text
    params = operation_params(app, response.json()["data"]["id"])
    assert params["deprovision"]["remove_volumes"] is True
    assert params["deprovision"]["volume_names"] == [state_volume, workspace_volume]
    detail = json.loads(audits(app, "runtime.deprovision")[0].detail_json)
    assert detail["confirmation"]["confirmation_id"] == gate["X-Confirmation-Id"]

    # 凭据一次性：同一凭据不能再用
    again = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume]},
        key="second-key", gate=gate,
    )
    assert again.status_code in (403, 409), again.text


def test_confirmation_intent_swap_is_rejected(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """确认「删一个卷」、执行「删两个卷」→ 摘要不符必须 403。"""
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
    gate = gate_for(client, admin_headers, runtime_id,
                    intent={"remove_volumes": True, "volume_names": [state_volume]})
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume, workspace_volume]},
        gate=gate,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CONFIRMATION_INTENT_MISMATCH"
    assert operations_of(app, runtime_id) == []


def test_default_deprovision_needs_no_confirmation(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    assert deprovision(client, admin_headers, runtime_id).status_code == 201


# ---------------------------------------------------------------------------
# 5) Runtime / Node 前置闸 + 人工回退
# ---------------------------------------------------------------------------
def test_deprovision_unknown_runtime_is_404(app, client: TestClient, admin_headers) -> None:
    response = deprovision(client, admin_headers, str(uuid.uuid4()))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RUNTIME_NOT_FOUND"


@pytest.mark.parametrize("status", ["online", "degraded"])
def test_deprovision_rejects_live_runtime(
    app, client: TestClient, admin_headers, monkeypatch, status: str
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app), status=status)
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "RUNTIME_NOT_REVOKED"
    assert operations_of(app, runtime_id) == []


@pytest.mark.parametrize("status", ["pending", "revoked", "offline"])
def test_deprovision_allowed_after_revoke(
    app, client: TestClient, admin_headers, monkeypatch, status: str
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app), status=status)
    assert deprovision(client, admin_headers, runtime_id).status_code == 201


def test_deprovision_without_node_returns_manual_command(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=None)
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "NODE_NOT_FOUND"
    command = error["details"]["manual_command"]
    assert enrollment_protocol.runtime_container_name(runtime_id) in command
    assert "docker volume rm" not in command  # 卷默认保留


def test_deprovision_offline_node_returns_manual_command(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app, status="offline"))
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "NODE_NOT_ONLINE"
    assert "docker rm -f" in error["details"]["manual_command"]


def test_deprovision_hub_disconnected_returns_manual_command(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app, online=False)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "NODE_NOT_ONLINE"


def test_deprovision_legacy_node_is_unsupported_with_manual_command(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app, capabilities=LEGACY))
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "NODE_PROVISION_UNSUPPORTED"
    assert "docker rm -f" in error["details"]["manual_command"]
    # 拒绝也要留 denied 审计（写后 commit）
    denied = [row for row in audits(app, "runtime.deprovision") if row.outcome == "denied"]
    assert denied and denied[-1].before_sha256 and denied[-1].after_sha256


def test_deprovision_requires_runtimes_write(app, client: TestClient, viewer_headers) -> None:
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = deprovision(client, viewer_headers, runtime_id)
    assert response.status_code == 403
    assert operations_of(app, runtime_id) == []


def test_deprovision_requires_nodes_write_in_addition_to_runtimes_write(
    app, client: TestClient, monkeypatch
) -> None:
    """双权限：只有 RUNTIMES_WRITE 不够（动作落在 Node 上）。"""
    from console.security import rbac
    from shared.protocols import roles as roles_mod

    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    user_id = make_user_with_role(app, RoleCode.RUNTIME_ADMIN, "dep-nodes-write")
    original = roles_mod.ROLE_PERMISSIONS[RoleCode.RUNTIME_ADMIN]
    trimmed = frozenset(p for p in original if p.value != "nodes:write")
    roles_mod.ROLE_PERMISSIONS[RoleCode.RUNTIME_ADMIN] = trimmed
    rbac._PERMISSION_CACHE.clear()
    try:
        csrf = login(client, "dep-nodes-write", OWNER_PASSWORD)
        response = deprovision(client, auth_headers(csrf), runtime_id)
        assert response.status_code == 403
    finally:
        roles_mod.ROLE_PERMISSIONS[RoleCode.RUNTIME_ADMIN] = original
        rbac._PERMISSION_CACHE.clear()


@pytest.mark.parametrize("operation_type", ["provision", "deprovision"])
def test_deprovision_blocked_by_in_flight_container_operation(
    app, client: TestClient, admin_headers, monkeypatch, operation_type: str
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    add_operation(app, runtime_id=runtime_id, node_id=node_id,
                  operation_type=operation_type, status="queued")
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "OPERATION_IN_PROGRESS"


def test_deprovision_allowed_when_previous_operation_is_reconcile_required(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """``reconcile_required`` 是人工出口：不能被它永久锁死（与 provision 同口径）。"""
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id)
    add_operation(app, runtime_id=runtime_id, node_id=node_id,
                  operation_type="provision", status="reconcile_required")
    assert deprovision(client, admin_headers, runtime_id).status_code == 201


# ---------------------------------------------------------------------------
# 6) 控制面下发（白名单过滤，未知键不透传）
# ---------------------------------------------------------------------------
def test_plane_payload_sends_whitelisted_deprovision_section(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
    gate = gate_for(client, admin_headers, runtime_id,
                    intent={"remove_volumes": True,
                            "volume_names": [state_volume, workspace_volume]})
    response = deprovision(
        client, admin_headers, runtime_id,
        body={"remove_volumes": True, "volume_names": [state_volume, workspace_volume]},
        gate=gate,
    )
    assert response.status_code == 201, response.text

    payload = dispatch(app, response.json()["data"]["id"])
    assert payload["operation_type"] == "deprovision"
    assert payload["runtime_id"] == runtime_id
    section = payload["deprovision"]
    assert set(section) <= deprovision_service.DEPROVISION_PAYLOAD_KEYS
    assert section["remove_volumes"] is True
    assert section["volume_names"] == [state_volume, workspace_volume]
    # 没有令牌要注入：payload 里不得出现任何 token 值
    assert "FA_ENROLLMENT_TOKEN" not in json.dumps(payload)


def test_plane_drops_unknown_deprovision_keys(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 201, response.text
    with app.state.session_factory() as db:
        operation = db.get(Operation, response.json()["data"]["id"])
        params = json.loads(operation.request_json)
        params["deprovision"]["binds"] = ["/var/run/docker.sock:/var/run/docker.sock"]
        params["deprovision"]["privileged"] = True
        params["privileged"] = True
        operation.request_json = json.dumps(params)
        db.add(operation)
        db.commit()

    payload = dispatch(app, response.json()["data"]["id"])
    assert "privileged" not in payload
    assert "binds" not in payload["deprovision"]
    assert "privileged" not in payload["deprovision"]


def test_plane_skips_deprovision_without_section(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """参数缺失（被人为破坏）→ 本 tick 不下发，而不是发一条空指令。"""
    from console.control.plane import ControlPlane

    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 201, response.text
    operation_id = response.json()["data"]["id"]
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        operation.request_json = json.dumps({"runtime_id": runtime_id})
        db.add(operation)
        db.commit()

    plane = ControlPlane(app.state.session_factory, app.state.settings, app.state.hub)
    with app.state.session_factory() as db:
        begin_immediate(db)
        specs = plane._collect_operations(db)
        db.commit()
    assert not [spec for spec in specs if spec.operation_id == operation_id]


# ---------------------------------------------------------------------------
# 7) 双端契约：Console 段 → Node Supervisor 真实校验 + 执行
# ---------------------------------------------------------------------------
def _node_supervisor(runtime_container: str):
    from node.backends import NoopBackend
    from node.supervisor import Supervisor, SupervisorConfig

    class _Healthy:
        async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
            return True

    async def _noop_sleep(_seconds: float) -> None:
        return None

    config = SupervisorConfig(
        node_id="node-1", container=runtime_container,
        health_url="http://runtime:8080/health", drain_seconds=0,
        health_poll_interval=0, health_timeout_seconds=0.05,
    )
    backend = NoopBackend()
    return Supervisor(config, backend, health_checker=_Healthy(), sleep=_noop_sleep), backend


def _seed_container(backend, *, runtime_id: str, container: str,
                    volume_names: list[str]) -> None:
    """在 NoopBackend 里放一个「已存在的受管容器」，让删除是真实命中（非幂等空删）。"""
    from node.container_spec import ContainerSpec

    backend.containers[container] = ContainerSpec(
        container_name=container,
        image="flash-agent-runtime:1.2.0",
        network="flash-agent_default",
        volumes=tuple(
            (name, target)
            for name, target in zip(volume_names, ("/data", "/workspace"), strict=False)
        ),
    )


def _target(runtime_id: str, container: str):
    from node.supervisor import ContainerTarget

    return ContainerTarget(
        container=container,
        health_url=f"http://{container}:8080/health",
        source="registry",
        runtime_id=runtime_id,
    )


def _console_section(app, client, headers, monkeypatch, *, remove_volumes: bool):
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=make_node(app))
    body: dict = {}
    gate = None
    if remove_volumes:
        state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
        body = {"remove_volumes": True, "volume_names": [state_volume, workspace_volume]}
        gate = gate_for(client, headers, runtime_id,
                        intent={"remove_volumes": True,
                                "volume_names": [state_volume, workspace_volume]})
    response = deprovision(client, headers, runtime_id, body=body, gate=gate)
    assert response.status_code == 201, response.text
    payload = dispatch(app, response.json()["data"]["id"])
    return runtime_id, payload


def test_console_deprovision_payload_is_accepted_and_executed_by_node(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    runtime_id, payload = _console_section(
        app, client, admin_headers, monkeypatch, remove_volumes=True
    )
    container = enrollment_protocol.runtime_container_name(runtime_id)
    volumes = list(payload["deprovision"]["volume_names"])
    supervisor, backend = _node_supervisor(container)
    _seed_container(backend, runtime_id=runtime_id, container=container, volume_names=volumes)

    result = asyncio.run(
        supervisor.execute("deprovision", params={"deprovision": payload["deprovision"]},
                           target=_target(runtime_id, container))
    )
    assert result.ok is True, result.error
    assert result.details["container_removed"] is True
    assert [p.phase for p in result.phases] == ["deprovisioning", "deprovisioned"]
    removed_volumes = [call for call in backend.calls if call[0] == "remove_volume"]
    assert len(removed_volumes) == 2
    assert container not in backend.containers


def test_console_deprovision_default_keeps_volumes_on_node(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """默认路径（不删卷）：Node 侧只删容器，一个 remove_volume 都不发。"""
    runtime_id, payload = _console_section(
        app, client, admin_headers, monkeypatch, remove_volumes=False
    )
    container = enrollment_protocol.runtime_container_name(runtime_id)
    supervisor, backend = _node_supervisor(container)
    _seed_container(backend, runtime_id=runtime_id, container=container,
                    volume_names=[f"{container}-data"])

    result = asyncio.run(
        supervisor.execute("deprovision", params={"deprovision": payload["deprovision"]},
                           target=_target(runtime_id, container))
    )
    assert result.ok is True, result.error
    assert result.details["container_removed"] is True
    assert result.details["removed_volumes"] == []
    assert not [call for call in backend.calls if call[0] == "remove_volume"]


def test_node_rejects_deprovision_without_explicit_volume_names() -> None:
    """卷默认保留的**服务端**口径：Node 侧对 remove_volumes=true 缺卷名必须拒绝。"""
    from node.supervisor import CommandRejected

    supervisor, _backend = _node_supervisor("fa-runtime-abcdef12")
    with pytest.raises(CommandRejected):
        asyncio.run(
            supervisor.execute(
                "deprovision",
                params={"deprovision": {"remove_volumes": True}},
                target=_target("rt-1", "fa-runtime-abcdef12"),
            )
        )


def test_node_rejects_unknown_deprovision_keys() -> None:
    from node.supervisor import CommandRejected

    supervisor, _backend = _node_supervisor("fa-runtime-abcdef12")
    with pytest.raises(CommandRejected):
        asyncio.run(
            supervisor.execute(
                "deprovision",
                params={"deprovision": {"binds": ["/var/run/docker.sock:/var/run/docker.sock"]}},
                target=_target("rt-1", "fa-runtime-abcdef12"),
            )
        )


# ---------------------------------------------------------------------------
# 8) :purge 集成（D8-2 孤儿容器闸 + 二次确认 + 审计）
# ---------------------------------------------------------------------------
def test_purge_never_provisioned_runtime_keeps_v111_behaviour(
    app, client: TestClient, admin_headers
) -> None:
    runtime_id = make_runtime(app, node_id=make_node(app), status="revoked")
    response = purge(client, admin_headers, runtime_id)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["deleted"] is True
    assert data["container_presence"] == "never_provisioned"
    assert data["forced"] is False


def test_purge_blocked_when_managed_container_may_exist(
    app, client: TestClient, admin_headers
) -> None:
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded")

    response = purge(client, admin_headers, runtime_id)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "RUNTIME_CONTAINER_PRESENT"
    assert error["details"]["container_name"] == enrollment_protocol.runtime_container_name(
        runtime_id
    )
    assert "docker rm -f" in error["details"]["manual_command"]
    # 没删：Runtime 仍在
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id) is not None


def test_purge_allowed_after_successful_deprovision(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    hub_online(monkeypatch, app)
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded",
                  created_at="2026-11-27T01:00:00Z")
    response = deprovision(client, admin_headers, runtime_id)
    assert response.status_code == 201, response.text
    # 模拟 Node 回报终态 succeeded（控制面写入路径）
    with app.state.session_factory() as db:
        operation = db.get(Operation, response.json()["data"]["id"])
        operation.status = "succeeded"
        operation.phase = "deprovisioned"
        db.add(operation)
        db.commit()

    purge_response = purge(client, admin_headers, runtime_id)
    assert purge_response.status_code == 200, purge_response.text
    assert purge_response.json()["data"]["container_presence"] == "deprovisioned"


def test_purge_allowed_after_failed_provision(app, client: TestClient, admin_headers) -> None:
    """provision 失败 = Node 已回滚删容器（卷保留）→ 不拦 purge。"""
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="pending")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="failed")
    response = purge(client, admin_headers, runtime_id)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["container_presence"] == "provision_failed"


def test_purge_reconcile_required_is_still_busy(app, client: TestClient, admin_headers) -> None:
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="reconcile_required")
    response = purge(client, admin_headers, runtime_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "RUNTIME_BUSY"


def test_purge_force_requires_system_admin(
    app, client: TestClient, admin_headers
) -> None:
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded")
    make_user_with_role(app, RoleCode.RUNTIME_ADMIN, "purge-force-admin")
    csrf = login(client, "purge-force-admin", OWNER_PASSWORD)

    response = purge(client, auth_headers(csrf), runtime_id, force=True)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PURGE_FORCE_FORBIDDEN"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id) is not None


def test_purge_force_requires_confirmation(app, client: TestClient, admin_headers) -> None:
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded")

    response = purge(client, admin_headers, runtime_id, force=True)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id) is not None


def test_purge_force_with_confirmation_deletes_and_audits(
    app, client: TestClient, admin_headers
) -> None:
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded")
    container = enrollment_protocol.runtime_container_name(runtime_id)
    gate = purge_gate_for(client, admin_headers, runtime_id, presence="provisioned",
                          container_name=container)

    response = purge(client, admin_headers, runtime_id, force=True, gate=gate)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["deleted"] is True
    assert data["forced"] is True
    assert data["container_presence"] == "provisioned"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id) is None

    main_rows = audits(app, "runtime.purge")
    assert main_rows and main_rows[-1].before_sha256 and main_rows[-1].after_sha256
    force_rows = audits(app, "runtime.purge_force")
    assert len(force_rows) == 1
    force_row = force_rows[0]
    assert force_row.before_sha256 and force_row.after_sha256
    assert force_row.target_id == runtime_id
    detail = json.loads(force_row.detail_json)
    assert detail["container_name"] == container
    assert detail["container_presence"] == "provisioned"
    assert "docker rm -f" in detail["manual_command"]


def test_purge_force_confirmation_intent_swap_is_rejected(
    app, client: TestClient, admin_headers
) -> None:
    """确认时判定的容器状态与执行时不一致 → 403（防「确认后环境变了还照删」）。"""
    node_id = make_node(app)
    runtime_id = make_runtime(app, node_id=node_id, status="revoked")
    container = enrollment_protocol.runtime_container_name(runtime_id)
    gate = purge_gate_for(client, admin_headers, runtime_id, presence="deprovisioned",
                          container_name=container)
    add_operation(app, runtime_id=runtime_id, node_id=node_id, status="succeeded")

    response = purge(client, admin_headers, runtime_id, force=True, gate=gate)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CONFIRMATION_INTENT_MISMATCH"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id) is not None


def test_purge_force_is_additive_not_required_without_container(
    app, client: TestClient, admin_headers
) -> None:
    """没有容器证据时不需要 force：默认路径仍然 200（兼容 v1.1 行为）。"""
    runtime_id = make_runtime(app, node_id=make_node(app), status="revoked")
    assert purge(client, admin_headers, runtime_id).status_code == 200


# ---------------------------------------------------------------------------
# 9) 人工回退：部署命令仍然可用（provisioning 不改变注册流）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("node_kind", ["no_node", "capable_node", "legacy_node"])
def test_manual_deployment_command_still_issued(
    app, client: TestClient, admin_headers, node_kind: str
) -> None:
    """无 Node / 新 Node / 旧 Node 三态下 ``POST /runtimes/{id}/enrollment`` 都照旧可用。"""
    if node_kind == "no_node":
        node_id = None
    elif node_kind == "capable_node":
        node_id = make_node(app)
    else:
        node_id = make_node(app, capabilities=LEGACY)
    runtime_id = make_runtime(app, node_id=node_id, status="pending")

    response = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment", headers=admin_headers)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    command = data["deployment"]["command"]
    container = enrollment_protocol.runtime_container_name(runtime_id)
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)
    assert f"--name {container}" in command
    assert state_volume in command and workspace_volume in command
    assert "docker run -d" in command
    assert data["deployment"]["token_env"] == "FA_ENROLLMENT_TOKEN"


def test_teardown_command_matches_deployment_naming() -> None:
    runtime_id = str(uuid.uuid4())
    container = enrollment_protocol.runtime_container_name(runtime_id)
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime_id)

    keep = enrollment_protocol.runtime_teardown_command(runtime_id=runtime_id)
    assert keep.splitlines()[0] == f"docker rm -f {container}"
    assert "docker volume rm" not in keep

    wipe = enrollment_protocol.runtime_teardown_command(runtime_id=runtime_id,
                                                        remove_volumes=True)
    assert "docker volume rm" in wipe
    assert state_volume in wipe and workspace_volume in wipe


def test_deprovision_manual_fallback_matches_auto_naming(
    app, client: TestClient, admin_headers, monkeypatch
) -> None:
    """自动路径被拒时给出的 manual_command 与**自动 provisioning 的容器名/卷名同源**。"""
    hub_online(monkeypatch, app)
    runtime_id = make_runtime(app, node_id=None)
    response = deprovision(client, admin_headers, runtime_id)
    command = response.json()["error"]["details"]["manual_command"]
    assert command == enrollment_protocol.runtime_teardown_command(runtime_id=runtime_id)
