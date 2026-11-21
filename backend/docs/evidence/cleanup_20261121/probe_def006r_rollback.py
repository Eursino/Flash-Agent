"""DEF-006R 探针：``config_rollback`` 操作是否会终态、``in_flight`` 是否归零。

不依赖 pytest，可对**任意 commit**运行（修复前/修复后各跑一次，输出即 before/after 证据）：

    cd <backend 仓库根>
    .venv/bin/python docs/evidence/cleanup_20261121/probe_def006r_rollback.py

流程（与线上同一条代码路径）：

1. 迁移一个临时库，建 Runtime；
2. 发布 v1 → 应用 → 发布 v2 → 应用（此时 last_good=v1、desired=applied=v2）；
3. 创建 ``config_rollback`` 操作（``target_version_id=v1``）+ ``rollback_runtime`` +
   ``accepted/config_pending`` —— 这正是 rollback 路由做的事；
4. Runtime 上报 ``CONFIG_APPLIED``（走 ``handlers._handle_config_applied``，与 WebSocket 同一函数）；
5. 输出操作状态 / finished_at / ``in_flight`` 计数。

修复前期望：``status=accepted``、``finished_at=null``、``in_flight=1``（DEF-006R）。
修复后期望：``status=succeeded``、``finished_at`` 有值、``in_flight=0``。
"""

from __future__ import annotations

import json
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[3]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from tests.conftest import upgrade  # noqa: E402

from console.control import handlers  # noqa: E402
from console.db.models import Operation, Runtime, TestRun  # noqa: E402
from console.services import config_service, operation_service  # noqa: E402
from shared.protocols.config_schema import default_runtime_config  # noqa: E402
from shared.protocols.envelope import Envelope, EnvelopeType  # noqa: E402

OPEN_OPERATION_STATUSES = ("queued", "accepted", "running", "unknown", "reconcile_required")
OPEN_TEST_STATUSES = ("queued", "running")


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def body(**runner) -> dict:
    value = default_runtime_config()
    value["runner"].update(runner)
    return value


def in_flight(factory, runtime_id: str) -> int:
    with factory() as db:
        operations = (
            db.query(Operation)
            .filter(Operation.runtime_id == runtime_id,
                    Operation.status.in_(OPEN_OPERATION_STATUSES))
            .count()
        )
        runs = (
            db.query(TestRun)
            .filter(TestRun.runtime_id == runtime_id, TestRun.status.in_(OPEN_TEST_STATUSES))
            .count()
        )
    return int(operations) + int(runs)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="fa-def006r-probe-"))
    db_url = f"sqlite:///{workdir / 'console.db'}"
    upgrade(db_url)

    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        allowed_origins="http://localhost:5173",
        db_fs_guard_enabled=False,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=f"Probe-{uuid.uuid4().hex[:16]}",
    )
    (workdir / "backups").mkdir(parents=True, exist_ok=True)
    app = create_app(settings)
    factory = app.state.session_factory

    runtime_id = str(uuid.uuid4())
    with factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name="probe-rt", status="online",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json="[]", created_at=now(), updated_at=now(),
        ))
        db.commit()

    with factory() as db:
        template = config_service.create_template(
            db, name="probe-tpl", scope_type="runtime", scope_id=runtime_id,
            body=body(max_model_calls=2), created_by=None,
        )
        v1 = config_service.create_version(
            db, template_id=template.id, body=body(max_model_calls=2),
            change_summary="v1", created_by=None,
        )
        config_service.validate_version(db, v1.id)
        config_service.publish_version(db, version_id=v1.id, publisher_id="system")
        db.commit()
        template_id, v1_id = template.id, v1.id

    with factory() as db:
        config_service.mark_applied(db, runtime_id, v1_id)
        db.commit()

    with factory() as db:
        v2 = config_service.create_version(
            db, template_id=template_id, body=body(max_model_calls=5),
            change_summary="v2", created_by=None,
        )
        config_service.validate_version(db, v2.id)
        config_service.publish_version(db, version_id=v2.id, publisher_id="system")
        db.commit()
        v2_id = v2.id

    with factory() as db:
        config_service.mark_applied(db, runtime_id, v2_id)
        db.commit()

    # ---- 回滚：与 POST /runtimes/{id}/config:rollback 相同的三步 ----
    with factory() as db:
        operation, _replayed = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="config_rollback",
            idempotency_key=f"probe-{uuid.uuid4()}", requested_by=None,
            params={"target_version_id": v1_id, "reason": "probe-def006r"},
        )
        result = config_service.rollback_runtime(db, runtime_id, v1_id)
        operation_service.transition(
            db, operation, "accepted", phase="config_pending", message="等待 Runtime 应用回滚配置"
        )
        db.commit()
        operation_id = operation.id
        target = result["target_version_id"]

    before_report = in_flight(factory, runtime_id)

    # ---- Runtime 上报 CONFIG_APPLIED（与线上同一处理函数）----
    with factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        handlers._handle_config_applied(
            db, device_type="runtime", device_id=runtime_id,
            envelope=Envelope(
                type=EnvelopeType.CONFIG_APPLIED,
                payload={"version_id": target, "sha256": config_service.body_sha256(effective)},
            ),
            settings=settings,
        )
        db.commit()

    with factory() as db:
        row = db.get(Operation, operation_id)
        payload = {
            "target_version_id": target,
            "params": operation_service.request_params(row),
            "operation": {
                "id": row.id,
                "type": row.operation_type,
                "status": row.status,
                "phase": row.phase,
                "finished_at": row.finished_at,
                "error_code": row.error_code,
            },
        }
    payload["in_flight_before_report"] = before_report
    payload["in_flight_after_report"] = in_flight(factory, runtime_id)
    payload["verdict"] = (
        "PASS" if payload["operation"]["status"] in {"succeeded", "failed", "timed_out", "cancelled"}
        and payload["in_flight_after_report"] == 0 else "STUCK"
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
