"""Node Supervisor 测试：命令白名单、有序重启阶段、健康失败、reconcile。"""

from __future__ import annotations

import pytest

from node.backends import BackendUnavailable, DockerApiBackend, NoopBackend
from node.supervisor import CommandRejected, Supervisor, SupervisorConfig


class FakeHealth:
    def __init__(self, results: list[bool]) -> None:
        self.results = list(results)
        self.checks = 0

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        self.checks += 1
        if not self.results:
            return False
        return self.results.pop(0)


async def _noop_sleep(_seconds: float) -> None:
    return None


def make_supervisor(healthy: list[bool] = (True,)) -> tuple[Supervisor, NoopBackend, FakeHealth]:
    backend = NoopBackend()
    health = FakeHealth(list(healthy))
    config = SupervisorConfig(
        node_id="node-1",
        container="flash-agent-runtime",
        health_url="http://runtime:8080/health",
        drain_seconds=0,
        health_poll_interval=0,
        health_timeout_seconds=0.05,
    )
    return Supervisor(config, backend, health_checker=health, sleep=_noop_sleep), backend, health


async def test_restart_runs_phases_in_order() -> None:
    supervisor, backend, _health = make_supervisor([False, True])
    result = await supervisor.execute("restart")
    assert result.ok is True
    assert backend.calls == [
        ("stop", "flash-agent-runtime", {}),
        ("start", "flash-agent-runtime", {}),
    ]
    assert [p.phase for p in result.phases] == [
        "draining", "stopping", "starting", "health_checking", "online"
    ]
    assert result.phases[-1].status == "succeeded"


async def test_restart_reports_failure_when_health_never_passes() -> None:
    supervisor, _, _ = make_supervisor([False, False, False])
    result = await supervisor.execute("restart")
    assert result.ok is False
    assert result.error == "health_check_failed"
    assert result.phases[-1].phase == "failed"


async def test_whitelist_rejects_orbidden_actions() -> None:
    supervisor, _, _ = make_supervisor()
    for action in ("exec", "docker-compose up", "pull", "rm -rf /"):
        with pytest.raises(CommandRejected):
            await supervisor.execute(action)


async def test_whitelist_rejects_parameter_passthrough() -> None:
    supervisor, _, _ = make_supervisor()
    with pytest.raises(CommandRejected):
        await supervisor.execute("restart", params={"command": "sh -c 'rm -rf /'"})
    with pytest.raises(CommandRejected):
        await supervisor.execute("restart", params={"image": "evil:latest"})
    with pytest.raises(CommandRejected):
        await supervisor.execute("restart", params={"compose_file": "/tmp/x.yml"})


async def test_reconcile_reports_unknown_state() -> None:
    supervisor, _, _ = make_supervisor([False])
    result = await supervisor.execute("reconcile")
    assert result.ok is False
    assert result.error == "reconcile_required"

    supervisor2, _, _ = make_supervisor([True])
    ok = await supervisor2.execute("reconcile")
    assert ok.ok is True


async def test_health_action() -> None:
    supervisor, backend, _ = make_supervisor([True])
    result = await supervisor.execute("health")
    assert result.ok is True
    assert backend.calls == []


async def test_docker_backend_refuses_socket() -> None:
    with pytest.raises(BackendUnavailable):
        DockerApiBackend("unix:///var/run/docker.sock")
    with pytest.raises(BackendUnavailable):
        DockerApiBackend("http://docker.sock")


# --- HTTP 服务层 ---
def test_node_service_exposes_health_and_whitelist() -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        actions = client.get("/actions").json()["allowed"]
        assert actions == [
            "health", "reconcile", "recreate", "restart", "rollback", "start", "stop", "upgrade"
        ]


def test_node_service_rejects_non_whitelisted_action() -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    with TestClient(app) as client:
        response = client.post("/actions/exec")
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "COMMAND_REJECTED"


def test_node_service_refuses_container_action_without_backend() -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    with TestClient(app) as client:
        response = client.post("/actions/restart")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "BACKEND_UNAVAILABLE"
