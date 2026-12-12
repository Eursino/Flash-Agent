"""M-07：Operation 幂等键必须绑定「目标 + 操作类型」（OPS-003）。

对应报告：docs/code_review_report_backend_20261119_1.md → M-07

- 同一 Key + 同目标 + 同类型 → 200 重放，返回同一 Operation（不重复创建）；
- 同一 Key 换 runtime / 换 operation_type / 换 node → 409 ``IDEMPOTENCY_KEY_CONFLICT``；
- 幂等判定只有一处实现：``console.services.operation_service.create_operation``，
  ``console.api.routes.ops`` 不再自行查询既有 Operation；
- 路由级副作用（升级前备份）只在真正新建 Operation 时发生，重放不重复备份。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from console.api.errors import ApiError
from console.db.models import Backup, Node, Operation, Runtime
from console.services import operation_service
from tests.conftest import requires_pg_client_tools


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-idem", node_id: str | None = None) -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id, node_id=node_id, name=name, status="online",
                runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
                created_at=now(), updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def make_node(app, name: str = "node-idem") -> str:
    node_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Node(
                id=node_id, name=name, host_label="", status="online", version="",
                protocol_version="", capabilities_json="[]",
                created_at=now(), updated_at=now(),
            )
        )
        db.commit()
    return node_id


def _create_runtime_via_api(client: TestClient, headers: dict, name: str) -> str:
    response = client.post("/api/v1/runtimes", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


# --------------------------------------------------------------- API 层 ---
def test_same_key_same_target_replays_same_operation(
    app, client: TestClient, admin_headers
) -> None:
    runtime_id = _create_runtime_via_api(client, admin_headers, "rt-idem-same")
    headers = {**admin_headers, "Idempotency-Key": "m07-same-target"}
    body = {"operation_type": "restart"}

    first = client.post(f"/api/v1/runtimes/{runtime_id}/operations", json=body, headers=headers)
    assert first.status_code == 201, first.text
    operation_id = first.json()["data"]["id"]

    replay = client.post(f"/api/v1/runtimes/{runtime_id}/operations", json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == operation_id
    assert replay.json()["data"]["status"] == "queued"

    with app.state.session_factory() as db:
        assert db.query(Operation).filter(Operation.idempotency_key == "m07-same-target").count() == 1


def test_same_key_other_runtime_conflicts(app, client: TestClient, admin_headers) -> None:
    runtime_a = _create_runtime_via_api(client, admin_headers, "rt-idem-a")
    runtime_b = _create_runtime_via_api(client, admin_headers, "rt-idem-b")
    headers = {**admin_headers, "Idempotency-Key": "m07-other-runtime"}
    body = {"operation_type": "restart"}

    first = client.post(f"/api/v1/runtimes/{runtime_a}/operations", json=body, headers=headers)
    assert first.status_code == 201, first.text
    operation_id = first.json()["data"]["id"]

    conflict = client.post(f"/api/v1/runtimes/{runtime_b}/operations", json=body, headers=headers)
    assert conflict.status_code == 409, conflict.text
    error = conflict.json()["error"]
    assert error["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert "不同的目标或操作类型" in error["message"]
    assert error["details"]["operation_id"] == operation_id
    assert "runtime_id" in error["details"]["conflict_fields"]

    with app.state.session_factory() as db:
        # 冲突请求不得创建第二条 Operation（被拒绝，而不是被吞掉）
        assert db.query(Operation).filter(Operation.idempotency_key == "m07-other-runtime").count() == 1


def test_same_key_other_operation_type_conflicts(app, client: TestClient, admin_headers) -> None:
    runtime_id = _create_runtime_via_api(client, admin_headers, "rt-idem-type")
    headers = {**admin_headers, "Idempotency-Key": "m07-other-type"}

    first = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "restart"}, headers=headers,
    )
    assert first.status_code == 201, first.text

    conflict = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "stop"}, headers=headers,
    )
    assert conflict.status_code == 409, conflict.text
    error = conflict.json()["error"]
    assert error["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert error["details"]["conflict_fields"] == ["operation_type"]
    assert error["details"]["existing"]["operation_type"] == "restart"
    assert error["details"]["requested"]["operation_type"] == "stop"


@requires_pg_client_tools  # 升级链路先做 PG 备份（需 pg_dump/pg_restore）
def test_upgrade_replay_does_not_run_backup_twice(app, client: TestClient, admin_headers) -> None:
    """重放同 Key 不得重复产生升级前备份（证明幂等判定先于路由级副作用）。"""
    runtime_id = _create_runtime_via_api(client, admin_headers, "rt-idem-upgrade")
    headers = {**admin_headers, "Idempotency-Key": "m07-upgrade-replay"}
    body = {
        "operation_type": "upgrade",
        "params": {"target_image": "flash-agent-runtime:0.2.0"},
    }

    first = client.post(f"/api/v1/runtimes/{runtime_id}/operations", json=body, headers=headers)
    assert first.status_code == 201, first.text
    operation_id = first.json()["data"]["id"]

    replay = client.post(f"/api/v1/runtimes/{runtime_id}/operations", json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == operation_id

    with app.state.session_factory() as db:
        assert db.query(Backup).count() == 1, "重放不得再次执行升级前备份"
        operation = db.get(Operation, operation_id)
        params = operation_service.request_params(operation)
        assert params["backup_id"]


# ----------------------------------------------------------- Service 层 ---
def test_service_create_then_replay_returns_same_operation(app) -> None:
    runtime_id = make_runtime(app, "rt-svc-replay", node_id=None)
    with app.state.session_factory() as db:
        first, replayed = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="svc-same", requested_by=None, params={"reason": "t"},
        )
        assert replayed is False
        second, replayed_again = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="svc-same", requested_by=None, params={"reason": "different"},
        )
        db.commit()
        assert replayed_again is True
        assert second.id == first.id
        assert db.query(Operation).count() == 1


def test_service_replay_different_runtime_raises_409(app) -> None:
    runtime_a = make_runtime(app, "rt-svc-a", node_id=None)
    runtime_b = make_runtime(app, "rt-svc-b", node_id=None)
    with app.state.session_factory() as db:
        operation_service.create_operation(
            db, runtime_id=runtime_a, node_id=None, operation_type="restart",
            idempotency_key="svc-runtime", requested_by=None, params={},
        )
        with pytest.raises(ApiError) as excinfo:
            operation_service.create_operation(
                db, runtime_id=runtime_b, node_id=None, operation_type="restart",
                idempotency_key="svc-runtime", requested_by=None, params={},
            )
        db.rollback()
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "IDEMPOTENCY_KEY_CONFLICT"
    assert excinfo.value.details["conflict_fields"] == ["runtime_id"]


def test_service_replay_different_type_raises_409(app) -> None:
    runtime_id = make_runtime(app, "rt-svc-type", node_id=None)
    with app.state.session_factory() as db:
        operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="svc-type", requested_by=None, params={},
        )
        with pytest.raises(ApiError) as excinfo:
            operation_service.create_operation(
                db, runtime_id=runtime_id, node_id=None, operation_type="stop",
                idempotency_key="svc-type", requested_by=None, params={},
            )
        db.rollback()
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "IDEMPOTENCY_KEY_CONFLICT"
    assert excinfo.value.details["conflict_fields"] == ["operation_type"]


def test_service_node_targeted_replay_and_conflict(app) -> None:
    """node 目标的操作（runtime 目标为空）同样受幂等键绑定约束。"""
    node_a = make_node(app, "node-svc-a")
    node_b = make_node(app, "node-svc-b")
    with app.state.session_factory() as db:
        first, replayed = operation_service.create_operation(
            db, runtime_id=None, node_id=node_a, operation_type="restart",
            idempotency_key="svc-node", requested_by=None, params={},
        )
        assert replayed is False
        same, replayed_again = operation_service.create_operation(
            db, runtime_id=None, node_id=node_a, operation_type="restart",
            idempotency_key="svc-node", requested_by=None, params={},
        )
        assert replayed_again is True and same.id == first.id

        with pytest.raises(ApiError) as excinfo:
            operation_service.create_operation(
                db, runtime_id=None, node_id=node_b, operation_type="restart",
                idempotency_key="svc-node", requested_by=None, params={},
            )
        db.rollback()
    assert excinfo.value.code == "IDEMPOTENCY_KEY_CONFLICT"
    assert excinfo.value.details["conflict_fields"] == ["node_id"]


def test_service_prepare_params_only_runs_on_create(app) -> None:
    """``prepare_params``（升级前备份等副作用）只在新建时执行一次。"""
    runtime_id = make_runtime(app, "rt-svc-prepare", node_id=None)
    calls: list[dict] = []

    def prepare(current: dict) -> dict:
        calls.append(dict(current))
        return {**current, "backup_id": f"b{len(calls)}"}

    with app.state.session_factory() as db:
        first, replayed = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="upgrade",
            idempotency_key="svc-prepare", requested_by=None,
            params={"target_image": "flash-agent-runtime:0.2.0"}, prepare_params=prepare,
        )
        assert replayed is False and len(calls) == 1
        assert operation_service.request_params(first)["backup_id"] == "b1"

        second, replayed_again = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="upgrade",
            idempotency_key="svc-prepare", requested_by=None,
            params={"target_image": "flash-agent-runtime:0.2.0"}, prepare_params=prepare,
        )
        db.commit()
        assert replayed_again is True and second.id == first.id
        assert len(calls) == 1, "重放不得触发 prepare_params 副作用"
