"""INFO-06（P3）：回滚到「当前已应用版本」是空操作，旧实现要等 120s 补偿扫描才终态。

测试 R2 现场：``config_rollback`` 目标 = 当前 applied 版本，Runtime 无需重新应用，也
就不会上报 ``CONFIG_APPLIED``；操作只能停到 ``accepted/config_pending``，靠
``control_command_ttl_seconds × 2``（120s）的补偿扫描收敛为 ``succeeded``。
``in_flight_tasks`` 因此假性挂 2 分钟，卡住「重启/升级前 in_flight 必须为 0」的门禁。

修复：回滚路由在目标版本已经 = 当前 ``applied``/``desired`` 时直接给终态
（``succeeded/applied`` + ``finished_at``），不再等设备回报。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from console.api.routes.fleet import _runtimes_payload
from console.db.models import Operation, Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_runtime(app, name: str = "rt-info06") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
            created_at=_now(), updated_at=_now(),
        ))
        db.commit()
    return runtime_id


def _publish(app, runtime_id: str, **runner) -> str:
    body = default_runtime_config()
    body["runner"].update(runner)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"info06-{runtime_id[:8]}", scope_type="runtime",
            scope_id=runtime_id, body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="info06", created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def test_noop_rollback_reaches_terminal_state_immediately(
    client: TestClient, app, admin_headers: dict[str, str]
) -> None:
    """回滚到当前已应用版本 → 202 且操作立即 succeeded（不等 120s 补偿扫描）。"""
    runtime_id = _make_runtime(app)
    version_id = _publish(app, runtime_id, max_model_calls=1)
    with app.state.session_factory() as db:
        config_service.set_desired(db, runtime_id, version_id)
        config_service.mark_applied(db, runtime_id, version_id)
        db.commit()

    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:rollback",
        json={"reason": "info06-noop", "target_version_id": version_id},
        headers={**admin_headers, "Idempotency-Key": f"info06-{uuid.uuid4()}"},
    )
    assert response.status_code == 202, response.text
    operation_id = response.json()["data"]["operation_id"]

    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation is not None
        assert operation.status == "succeeded", operation.status
        assert operation.phase == "applied"
        assert operation.finished_at, "终态必须立即写 finished_at"
        runtime = db.get(Runtime, runtime_id)
        assert _runtimes_payload([runtime], db)[0]["in_flight_tasks"] == 0


def test_real_rollback_still_waits_for_device_report(
    client: TestClient, app, admin_headers: dict[str, str]
) -> None:
    """非空操作（目标≠当前 applied）仍必须等设备回报，不能被快修误判为已成功。"""
    runtime_id = _make_runtime(app, name="rt-info06-real")
    v1 = _publish(app, runtime_id, max_model_calls=2)
    with app.state.session_factory() as db:
        template_id = db.get(config_service.ConfigVersion, v1).template_id
        body = default_runtime_config()
        body["runner"]["max_model_calls"] = 1
        v2 = config_service.create_version(
            db, template_id=template_id, body=body, change_summary="v2", created_by=None,
        )
        config_service.validate_version(db, v2.id)
        config_service.publish_version(db, version_id=v2.id, publisher_id="system")
        config_service.set_desired(db, runtime_id, v2.id)
        config_service.mark_applied(db, runtime_id, v2.id)
        db.commit()
        v1_id, v2_id = v1, v2.id

    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:rollback",
        json={"reason": "info06-real", "target_version_id": v1_id},
        headers={**admin_headers, "Idempotency-Key": f"info06-{uuid.uuid4()}"},
    )
    assert response.status_code == 202, response.text
    operation_id = response.json()["data"]["operation_id"]
    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation.status in {"accepted", "running"}, operation.status
        assert _runtimes_payload([db.get(Runtime, runtime_id)], db)[0][
            "in_flight_tasks"
        ] == 1
        assert db.get(Runtime, runtime_id).desired_version_id == v1_id
