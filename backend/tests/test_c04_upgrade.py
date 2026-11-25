"""C-04：容器 recreate / 镜像 upgrade / rollback（失败回退、卷数据保留、升级前备份）。

覆盖：
- Supervisor 阶段顺序与卷保留；
- upgrade 必须先有 backup_id（否则拒绝），镜像必须是固定 tag/digest；
- 重建失败 → 自动回滚（镜像回退 + 卷保留 + 不谎报成功）；
- 升级后健康检查失败 → 回滚并返回 ``upgrade_failed_rolled_back``；
- 显式 rollback 到指定镜像；
- DockerApiBackend 重建时原样复制 Binds（数据卷）；
- Console API：upgrade 自动创建在线备份并注入 backup_id，非法镜像/参数被拒。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from node.backends import DockerApiBackend, NoopBackend, RecreateFailed
from node.supervisor import CommandRejected, Supervisor, SupervisorConfig
from tests.conftest import requires_pg_client_tools

VOLUMES = ["fa_runtime_data:/data"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class FakeHealth:
    def __init__(self, results: list[bool]) -> None:
        self.results = list(results)

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        return self.results.pop(0) if self.results else False


class SwitchHealth:
    """健康状态可切换：回滚成功后被后端切回 ok。"""

    def __init__(self, ok: bool = False) -> None:
        self.ok = ok
        self.checks = 0

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        self.checks += 1
        return self.ok


class RollingBackend(NoopBackend):
    def __init__(self, health: SwitchHealth) -> None:
        super().__init__()
        self.health = health

    async def rollback(self, container: str, **kwargs):  # type: ignore[override]
        result = await super().rollback(container, **kwargs)
        self.health.ok = True
        return result


async def _noop_sleep(_seconds: float) -> None:
    return None


def make_supervisor(
    backend: NoopBackend | RollingBackend,
    health,
) -> Supervisor:
    config = SupervisorConfig(
        node_id="node-1",
        container="flash-agent-runtime",
        health_url="http://runtime:8080/health",
        drain_seconds=0,
        health_poll_interval=0,
        health_timeout_seconds=0.02,
    )
    return Supervisor(config, backend, health_checker=health, sleep=_noop_sleep)


# --- Supervisor ---
async def test_recreate_preserves_volumes() -> None:
    backend = NoopBackend()
    supervisor = make_supervisor(backend, FakeHealth([True]))
    result = await supervisor.execute("recreate")

    assert result.ok is True
    assert result.details["volumes"] == VOLUMES
    assert ("recreate", "flash-agent-runtime",
            {"image": None, "preserve_volumes": True}) in backend.calls
    assert [p.phase for p in result.phases] == [
        "draining", "stopping", "recreating", "health_checking", "online"
    ]


async def test_upgrade_requires_backup_id_and_fixed_image() -> None:
    supervisor = make_supervisor(NoopBackend(), FakeHealth([True]))
    with pytest.raises(CommandRejected):
        await supervisor.execute("upgrade", params={"target_image": "runtime:0.2.0"})
    with pytest.raises(CommandRejected):
        await supervisor.execute(
            "upgrade", params={"target_image": "runtime:latest", "backup_id": "b1"}
        )
    with pytest.raises(CommandRejected):
        await supervisor.execute("upgrade", params={"backup_id": "b1"})
    with pytest.raises(CommandRejected):
        await supervisor.execute(
            "rollback", params={"target_image": "runtime:0.2.0", "command": "rm -rf /"}
        )


async def test_upgrade_success_reports_previous_and_target_image() -> None:
    backend = NoopBackend(current_image="flash-agent-runtime:0.1.0")
    supervisor = make_supervisor(backend, FakeHealth([True]))
    result = await supervisor.execute(
        "upgrade",
        params={"target_image": "flash-agent-runtime:0.2.0", "backup_id": "backup-1"},
    )

    assert result.ok is True
    assert result.details["previous_image"] == "flash-agent-runtime:0.1.0"
    assert result.details["target_image"] == "flash-agent-runtime:0.2.0"
    assert result.details["volumes"] == VOLUMES
    assert backend.current_image == "flash-agent-runtime:0.2.0"
    assert result.phases[0].phase == "backup_verified"
    assert [p.phase for p in result.phases] == [
        "backup_verified", "draining", "stopping", "recreating",
        "health_checking", "online",
    ]


async def test_upgrade_recreate_failure_rolls_back_and_keeps_volumes() -> None:
    backend = NoopBackend(fail_recreate=True, current_image="flash-agent-runtime:0.1.0")
    supervisor = make_supervisor(backend, FakeHealth([True]))
    result = await supervisor.execute(
        "upgrade",
        params={"target_image": "flash-agent-runtime:0.2.0", "backup_id": "backup-1"},
    )

    assert result.ok is False
    assert result.error == "upgrade_failed_rolled_back"
    assert result.details["rolled_back"] is True
    assert result.details["volumes"] == VOLUMES
    assert result.details["previous_image"] == "flash-agent-runtime:0.1.0"
    assert backend.current_image == "flash-agent-runtime:0.1.0"
    rollback_calls = [c for c in backend.calls if c[0] == "rollback"]
    assert rollback_calls and rollback_calls[0][2]["target_image"] == "flash-agent-runtime:0.1.0"
    assert result.phases[-1].phase == "rolled_back"


async def test_upgrade_health_failure_rolls_back_then_succeeds() -> None:
    health = SwitchHealth(ok=False)
    backend = RollingBackend(health)
    supervisor = make_supervisor(backend, health)
    result = await supervisor.execute(
        "upgrade",
        params={"target_image": "flash-agent-runtime:0.2.0", "backup_id": "backup-1"},
    )

    assert result.ok is False
    assert result.error == "upgrade_failed_rolled_back"
    assert result.details["rolled_back"] is True
    assert result.details["reason"] == "health_check_failed"
    assert backend.current_image == "flash-agent-runtime:0.1.0"
    assert result.phases[-1].phase == "rolled_back"


async def test_explicit_rollback_to_image() -> None:
    backend = NoopBackend(current_image="flash-agent-runtime:0.2.0")
    supervisor = make_supervisor(backend, FakeHealth([True]))
    result = await supervisor.execute(
        "rollback", params={"target_image": "flash-agent-runtime:0.1.0"}
    )

    assert result.ok is True
    assert backend.current_image == "flash-agent-runtime:0.1.0"
    assert result.details["volumes"] == VOLUMES
    assert "rolling_back" in [p.phase for p in result.phases]


async def test_rollback_without_target_is_rejected() -> None:
    supervisor = make_supervisor(NoopBackend(), FakeHealth([True]))
    with pytest.raises(CommandRejected):
        await supervisor.execute("rollback", params={})


# --- Docker API 后端 ---
async def test_docker_backend_recreate_copies_binds_and_image() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/containers/flash-agent-runtime/json"):
            return httpx.Response(200, json={
                "Image": "sha256:old",
                "Config": {"Image": "flash-agent-runtime:0.1.0", "Env": ["A=1"],
                           "Cmd": ["serve"], "Labels": {"fa.runtime": "rt-1"}},
                "HostConfig": {"Binds": VOLUMES, "RestartPolicy": {"Name": "unless-stopped"}},
            })
        if path.endswith("/rename"):
            return httpx.Response(204)
        if path.endswith("/containers/create"):
            seen["body"] = json.loads(request.content.decode())
            return httpx.Response(201, json={"Id": "new"})
        if path.endswith("/start"):
            return httpx.Response(204)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = DockerApiBackend("tcp://docker:2376", client=client)
    info = await backend.recreate("flash-agent-runtime", "flash-agent-runtime:0.2.0")
    await client.aclose()

    body = seen["body"]
    assert body["Image"] == "flash-agent-runtime:0.2.0"
    assert body["HostConfig"]["Binds"] == VOLUMES
    assert body["HostConfig"]["RestartPolicy"] == {"Name": "unless-stopped"}
    assert info["previous_image"] == "sha256:old"
    assert info["volumes"] == VOLUMES
    assert info["previous_container"].startswith("flash-agent-runtime-prev-")


async def test_docker_backend_create_failure_restores_old_container() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("/containers/flash-agent-runtime/json"):
            return httpx.Response(200, json={
                "Image": "sha256:old",
                "Config": {"Image": "flash-agent-runtime:0.1.0"},
                "HostConfig": {"Binds": VOLUMES},
            })
        if path.endswith("/containers/create"):
            return httpx.Response(500, text="no such image")
        if path.endswith("/rename") or path.endswith("/start"):
            return httpx.Response(204)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = DockerApiBackend("tcp://docker:2376", client=client)
    with pytest.raises(RecreateFailed) as excinfo:
        await backend.recreate("flash-agent-runtime", "flash-agent-runtime:0.2.0")
    await client.aclose()

    info = excinfo.value.info
    assert info["previous_image"] == "sha256:old"
    assert info["volumes"] == VOLUMES
    # 旧容器被改回原名并重新启动（升级失败不丢服务）
    assert any("/containers/flash-agent-runtime-prev-" in c and c.endswith("/rename") for c in calls)
    assert calls[-1].endswith("/containers/flash-agent-runtime/start")


# --- Console API ---
def _make_runtime(app, name: str = "rt-c04") -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
            created_at=now(), updated_at=now(),
        ))
        db.commit()
    return runtime_id


@requires_pg_client_tools  # 升级链路先做 PG 备份（需 pg_dump/pg_restore）
def test_upgrade_api_creates_backup_and_injects_backup_id(app, client, admin_headers) -> None:
    runtime_id = _make_runtime(app)
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "upgrade",
              "params": {"target_image": "flash-agent-runtime:0.2.0"}},
        headers={**admin_headers, "Idempotency-Key": "c04-upgrade-1"},
    )
    assert response.status_code == 201, response.text
    operation_id = response.json()["data"]["id"]

    from console.db.models import Backup, Operation
    from console.services import operation_service

    with app.state.session_factory() as db:
        operation = db.get(Operation, operation_id)
        params = operation_service.request_params(operation)
        assert params["target_image"] == "flash-agent-runtime:0.2.0"
        assert params["backup_id"]
        backup = db.get(Backup, params["backup_id"])
        assert backup is not None and backup.status == "succeeded"
        from pathlib import Path
        assert Path(backup.file_path).exists()

    # 审计：升级前备份留痕
    audit = client.get("/api/v1/audit-events?action=backup.create", headers=admin_headers)
    assert any(
        item["id"] == params["backup_id"] or item["target_id"] == params["backup_id"]
        for item in audit.json()["items"]
    ), audit.text


def test_upgrade_api_rejects_latest_and_unknown_params(app, client, admin_headers) -> None:
    runtime_id = _make_runtime(app, "rt-c04-bad")
    latest = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "upgrade",
              "params": {"target_image": "flash-agent-runtime:latest"}},
        headers={**admin_headers, "Idempotency-Key": "c04-upgrade-latest"},
    )
    assert latest.status_code == 400
    assert latest.json()["error"]["code"] == "INVALID_IMAGE"

    unknown = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "recreate",
              "params": {"target_image": "flash-agent-runtime:0.2.0", "command": "rm -rf /"}},
        headers={**admin_headers, "Idempotency-Key": "c04-upgrade-unknown"},
    )
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "INVALID_OPERATION_PARAMS"

    missing_backup_reason = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "upgrade",
              "params": {"target_image": "flash-agent-runtime:0.2.0", "skip_backup": True}},
        headers={**admin_headers, "Idempotency-Key": "c04-upgrade-skip"},
    )
    assert missing_backup_reason.status_code == 400
    assert missing_backup_reason.json()["error"]["code"] == "BACKUP_SKIP_REASON_REQUIRED"


def test_operation_result_details_persisted(app) -> None:
    from console.services import operation_service

    runtime_id = _make_runtime(app, "rt-c04-result")
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="upgrade",
            idempotency_key=f"c04-result-{uuid.uuid4()}", requested_by=None,
            params={"target_image": "flash-agent-runtime:0.2.0", "backup_id": "b1"},
        )
        operation_service.record_result(
            db, operation,
            {"previous_image": "flash-agent-runtime:0.1.0",
             "target_image": "flash-agent-runtime:0.2.0",
             "volumes": VOLUMES},
        )
        db.commit()
        payload = operation_service.serialize(db, operation)
    assert payload["result"]["volumes"] == VOLUMES
    assert payload["result"]["previous_image"] == "flash-agent-runtime:0.1.0"


def test_upgrade_api_skips_backup_with_reason(app, client, admin_headers) -> None:
    runtime_id = _make_runtime(app, "rt-c04-skip")
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "upgrade",
              "params": {"target_image": "flash-agent-runtime:0.2.0",
                         "skip_backup": True, "reason": "演练：无数据变更"}},
        headers={**admin_headers, "Idempotency-Key": "c04-upgrade-skip-ok"},
    )
    assert response.status_code == 201, response.text

    from console.db.models import Operation
    from console.services import operation_service

    with app.state.session_factory() as db:
        operation = db.get(Operation, response.json()["data"]["id"])
        params = operation_service.request_params(operation)
        assert "backup_id" not in params

    audit = client.get(
        "/api/v1/audit-events?action=operation.upgrade_skip_backup", headers=admin_headers
    )
    assert audit.json()["items"], audit.text
