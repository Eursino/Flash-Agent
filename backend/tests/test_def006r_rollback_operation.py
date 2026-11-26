"""DEF-006R 回归：``config_rollback`` 操作必须能终态，``in_flight_tasks`` 必须归零。

缺陷（R2 测试，P2）：
``operation_service.config_operation_for`` 只用 ``request_params['config_version_id']``
匹配操作，而回滚路由创建操作时只写 ``target_version_id``（且回滚到 last_good 时该值还是
空）。于是 Runtime 上报 ``CONFIG_APPLIED`` 时匹配不到任何操作 → 操作永远停在
``accepted/config_pending``，``in_flight_tasks`` 永久 ≥2，卡住「重启/升级前 in_flight 必须
为 0」的门禁。

修复：① 匹配同时认 ``config_version_id`` / ``target_version_id``（兼容存量数据）；
② 回滚路由把 ``rollback_runtime`` 解析出的真实目标写回操作参数；
③ 目标被后续版本覆盖的卡死操作按**终态** ``timed_out``（SUPERSEDED）收敛。

覆盖：
* 回滚（显式目标）→ 上报 CONFIG_APPLIED → 操作 succeeded、finished_at、in_flight=0；
* 回滚到 last_good（请求不传目标）→ 操作参数落定为真实目标，同样能终态；
* 存量数据只有 ``target_version_id`` 也能匹配（直接单测匹配函数）；
* 目标被后续发布覆盖 → 对账扫描把操作收敛为终态，in_flight 归零。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from console.api.routes.fleet import _runtimes_payload
from console.control import handlers
from console.db.models import Operation, Runtime
from console.services import config_service, operation_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_runtime(app, name: str = "rt-def006r") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=_now(),
                updated_at=_now(),
            )
        )
        db.commit()
    return runtime_id


def _body(**runner) -> dict:
    body = default_runtime_config()
    body["runner"].update(runner)
    return body


def _publish(app, runtime_id: str, body: dict, template_name: str,
             template_id: str | None = None) -> tuple[str, str]:
    """发布一个版本；返回 ``(template_id, version_id)``。"""
    with app.state.session_factory() as db:
        resolved_id = template_id
        if resolved_id is None:
            template = config_service.create_template(
                db, name=template_name, scope_type="runtime", scope_id=runtime_id,
                body=body, created_by=None,
            )
            resolved_id = template.id
        version = config_service.create_version(
            db, template_id=resolved_id, body=body, change_summary=template_name, created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return resolved_id, version.id


def _mark_applied(app, runtime_id: str, version_id: str) -> None:
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, version_id)
        db.commit()


def _in_flight(app, runtime_id: str) -> int:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        payload = _runtimes_payload([runtime], db)[0]
        return int(payload["in_flight_tasks"])


def _report_applied(app, runtime_id: str, version_id: str) -> None:
    """复刻 Runtime 上报 CONFIG_APPLIED（与 WebSocket 处理函数同一路径）。"""
    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        sha = config_service.body_sha256(effective)
        handlers._handle_config_applied(
            db,
            device_type="runtime",
            device_id=runtime_id,
            envelope=Envelope(
                type=EnvelopeType.CONFIG_APPLIED,
                payload={"version_id": version_id, "sha256": sha},
            ),
            settings=app.state.settings,
        )
        db.commit()


def _rollback(client: TestClient, headers: dict[str, str], runtime_id: str,
              target: str | None = None):
    payload: dict = {"reason": "def006r"}
    if target is not None:
        payload["target_version_id"] = target
    return client.post(
        f"/api/v1/runtimes/{runtime_id}/config:rollback",
        json=payload,
        headers={**headers, "Idempotency-Key": f"def006r-{uuid.uuid4()}"},
    )


def test_rollback_operation_reaches_terminal_state_and_clears_in_flight(
    client: TestClient, app, admin_headers: dict[str, str]
) -> None:
    """显式目标回滚：上报 CONFIG_APPLIED 后操作 succeeded、in_flight=0（修复前恒为 1）。"""
    runtime_id = _make_runtime(app)
    template_id, v1 = _publish(app, runtime_id, _body(max_model_calls=2), "def006r-tpl")
    _mark_applied(app, runtime_id, v1)
    _, v2 = _publish(app, runtime_id, _body(max_model_calls=1), "v2", template_id=template_id)
    _mark_applied(app, runtime_id, v2)

    response = _rollback(client, admin_headers, runtime_id, target=v1)
    assert response.status_code == 202, response.text
    operation_id = response.json()["data"]["operation_id"]

    # 回滚本身不产生终态（要等 Runtime 回报），此时 in_flight=1
    assert _in_flight(app, runtime_id) == 1

    _report_applied(app, runtime_id, v1)

    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation is not None
        assert operation.status == "succeeded", operation.status
        assert operation.phase == "applied"
        assert operation.finished_at, "终态必须写 finished_at"
    assert _in_flight(app, runtime_id) == 0, "回滚终态后 in_flight_tasks 必须归零"


def test_rollback_to_last_good_persists_resolved_target(
    client: TestClient, app, admin_headers: dict[str, str]
) -> None:
    """回滚到 last_good（请求不传目标）：操作参数必须落定为真实目标版本。"""
    runtime_id = _make_runtime(app, name="rt-def006r-lastgood")
    template_id, v1 = _publish(app, runtime_id, _body(max_model_calls=2), "def006r-lg-tpl")
    _mark_applied(app, runtime_id, v1)
    _, v2 = _publish(app, runtime_id, _body(max_model_calls=1), "bad", template_id=template_id)
    _mark_applied(app, runtime_id, v2)
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id).last_good_version_id == v1

    response = _rollback(client, admin_headers, runtime_id, target=None)
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["target_version_id"] == v1, data
    operation_id = data["operation_id"]

    with app.state.session_factory() as db:
        params = operation_service.request_params(db.get(Operation, operation_id))
        # 修复点：真实目标写回参数（两个键都写），上报按版本号匹配才不会落空
        assert params["config_version_id"] == v1, params
        assert params["target_version_id"] == v1, params

    _report_applied(app, runtime_id, v1)
    with app.state.session_factory() as db:
        assert db.get(Operation, operation_id).status == "succeeded"
    assert _in_flight(app, runtime_id) == 0


def test_legacy_operation_with_only_target_version_id_matches(app) -> None:
    """存量操作只写了 ``target_version_id``（R2 现场数据形状）也必须能匹配。"""
    runtime_id = _make_runtime(app, name="rt-def006r-legacy")
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="config_rollback",
            idempotency_key=f"legacy-{uuid.uuid4()}", requested_by=None,
            params={"target_version_id": "legacy-version"},
        )
        operation_service.transition(db, operation, "accepted", phase="config_pending")
        db.commit()
        matched = operation_service.config_operation_for(
            db, runtime_id, "legacy-version", types=("config_apply", "config_rollback")
        )
        assert matched is not None and matched.id == operation.id
        # 不同版本号不得误匹配
        assert operation_service.config_operation_for(
            db, runtime_id, "other-version", types=("config_apply", "config_rollback")
        ) is None
        db.commit()


def test_superseded_config_operation_settles_as_timed_out(app) -> None:
    """目标已被后续发布覆盖的卡死操作：对账扫描按终态收敛，in_flight 归零。"""
    runtime_id = _make_runtime(app, name="rt-def006r-stale")
    _, v1 = _publish(app, runtime_id, _body(max_model_calls=2), "def006r-stale-tpl")
    _mark_applied(app, runtime_id, v1)

    stale_created = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="config_rollback",
            idempotency_key=f"stale-{uuid.uuid4()}", requested_by=None,
            params={"target_version_id": "old-target-version",
                    "config_version_id": "old-target-version"},
        )
        operation.created_at = stale_created
        operation.started_at = stale_created
        operation_service.transition(db, operation, "accepted", phase="config_pending")
        db.add(operation)
        db.commit()
        operation_id = operation.id
    # 期望版本是 v1，卡死操作的 targets=old-target-version → 已被覆盖
    assert _in_flight(app, runtime_id) == 1

    with app.state.session_factory() as db:
        app.state.plane._sweep_stale_operations(db)
        db.commit()

    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        assert operation.status == "timed_out", operation.status
        assert operation.error_code == "SUPERSEDED"
        assert operation.finished_at
    assert _in_flight(app, runtime_id) == 0
