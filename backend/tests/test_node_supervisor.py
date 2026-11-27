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
NODE_TEST_TOKEN = "test-node-action-token"


@pytest.fixture()
def node_action_token(monkeypatch):
    """B-03：动作口默认 fail-closed，测试需显式注入口令。"""
    monkeypatch.setenv("FA_NODE_ACTION_TOKEN", NODE_TEST_TOKEN)
    monkeypatch.delenv("FA_ALLOW_INSECURE_INTERNAL", raising=False)
    return {"X-Node-Token": NODE_TEST_TOKEN}


def test_node_service_exposes_health_and_whitelist() -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        actions = client.get("/actions").json()["allowed"]
        assert actions == [
            # v1.2 F1 W2-3：provision 进动作白名单（编排在 node/provisioner.py）
            # v1.2 F1 W2-4：deprovision 进白名单（按 runtime_id 寻址 + Label 校验）
            "deprovision", "health", "provision", "reconcile", "recreate", "restart",
            "rollback", "start", "stop", "upgrade",
        ]


def test_node_service_rejects_non_whitelisted_action(node_action_token) -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    with TestClient(app) as client:
        response = client.post("/actions/exec", headers=node_action_token)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "COMMAND_REJECTED"


def test_node_service_refuses_container_action_without_backend(node_action_token, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    # 无后端时无法做归属 Label 校验 → 旁路动作 fail-closed（M-10）；
    # 关闭校验后回到「未配置后端」的 503 分支，验证两层防线各自生效。
    monkeypatch.setenv("FA_NODE_VERIFY_LABELS", "0")
    with TestClient(app) as client:
        response = client.post("/actions/restart", headers=node_action_token)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "BACKEND_UNAVAILABLE"


# --- B-03：管理口 fail-closed / M-10：旁路归属校验 ---
def test_runtime_execute_requires_token_when_not_configured(monkeypatch, tmp_path) -> None:
    from fastapi.testclient import TestClient

    from runtime.service import create_app

    monkeypatch.delenv("FA_RUNTIME_INTERNAL_TOKEN", raising=False)
    monkeypatch.delenv("FA_ALLOW_INSECURE_INTERNAL", raising=False)
    app = create_app(store=None, client=None, state_dir=str(tmp_path / "rt"))
    with TestClient(app) as client:
        response = client.post("/v1/execute", json={"messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 401, response.text
        assert "未配置" in response.json()["detail"]
        drain = client.post("/v1/drain", json={"resume": False})
        assert drain.status_code == 401


def test_runtime_execute_rejects_wrong_token(monkeypatch, tmp_path) -> None:
    from fastapi.testclient import TestClient

    from runtime.service import create_app

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "right-token")
    app = create_app(store=None, client=None, state_dir=str(tmp_path / "rt"))
    with TestClient(app) as client:
        assert client.post("/v1/drain", json={"resume": False},
                           headers={"X-Runtime-Token": "wrong"}).status_code == 401
        ok = client.post("/v1/drain", json={"resume": True},
                         headers={"X-Runtime-Token": "right-token"})
        assert ok.status_code == 200


def test_runtime_insecure_flag_must_be_explicit(monkeypatch, tmp_path) -> None:
    from fastapi.testclient import TestClient

    from runtime.service import create_app

    monkeypatch.delenv("FA_RUNTIME_INTERNAL_TOKEN", raising=False)
    monkeypatch.setenv("FA_ALLOW_INSECURE_INTERNAL", "1")
    app = create_app(store=None, client=None, state_dir=str(tmp_path / "rt"))
    with TestClient(app) as client:
        # 显式放行：不再 401，参数校验通过后进入执行链（配置缺失 → 结构化失败而非 401）
        response = client.post("/v1/drain", json={"resume": False})
        assert response.status_code == 200


def test_node_action_requires_token(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    monkeypatch.delenv("FA_NODE_ACTION_TOKEN", raising=False)
    monkeypatch.delenv("FA_ALLOW_INSECURE_INTERNAL", raising=False)
    with TestClient(app) as client:
        response = client.post("/actions/restart")
        assert response.status_code == 401
        assert "未配置" in response.json()["detail"]


def test_node_action_rejects_wrong_token(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from node.service import app

    monkeypatch.setenv("FA_NODE_ACTION_TOKEN", "node-secret")
    with TestClient(app) as client:
        assert client.post("/actions/restart",
                           headers={"X-Node-Token": "nope"}).status_code == 401


def test_node_action_bypass_verifies_container_ownership(monkeypatch) -> None:
    """M-10：HTTP 旁路也必须做归属 Label 校验（不能绕过 WSS 的检查）。"""
    from fastapi.testclient import TestClient

    import node.service as node_service
    from node.supervisor import Supervisor

    class InspectBackend(NoopBackend):
        def __init__(self, labels):
            super().__init__()
            self.labels = labels

        async def inspect(self, container: str):
            return {"Config": {"Labels": self.labels}}

    monkeypatch.setenv("FA_NODE_ACTION_TOKEN", NODE_TEST_TOKEN)
    monkeypatch.setenv("FA_NODE_ID", "node-1")
    monkeypatch.delenv("FA_NODE_RUNTIME_ID", raising=False)

    # 1) 归属正确 → 放行
    good = Supervisor(
        SupervisorConfig(node_id="node-1", container="flash-agent-runtime",
                         health_url="http://x/health"),
        InspectBackend({"com.flashagent.managed": "true", "com.flashagent.node_id": "node-1",
                        "com.flashagent.runtime_id": "rt-1"}),
    )
    app = node_service.create_app(supervisor=good, client=None)
    with TestClient(app) as client:
        response = client.post("/actions/health", headers={"X-Node-Token": NODE_TEST_TOKEN})
        assert response.status_code == 200, response.text

    # 2) 容器属于别的 Node → 拒绝
    bad = Supervisor(
        SupervisorConfig(node_id="node-1", container="flash-agent-runtime",
                         health_url="http://x/health"),
        InspectBackend({"com.flashagent.managed": "true", "com.flashagent.node_id": "node-2",
                        "com.flashagent.runtime_id": "rt-1"}),
    )
    app_bad = node_service.create_app(supervisor=bad, client=None)
    with TestClient(app_bad) as client:
        rejected = client.post("/actions/health", headers={"X-Node-Token": NODE_TEST_TOKEN})
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "COMMAND_REJECTED"
        assert "归属校验失败" in rejected.json()["error"]["message"]
        assert bad.backend.calls == []


def test_docker_backend_requires_tls() -> None:
    with pytest.raises(BackendUnavailable):
        DockerApiBackend("http://docker:2375")
    with pytest.raises(BackendUnavailable):
        DockerApiBackend("docker:2376")
    assert DockerApiBackend("tcp://docker:2376").base_url == "https://docker:2376"
    assert DockerApiBackend("https://docker:2376/").base_url == "https://docker:2376"


# --- 错误面收敛：inspect 404 / 连接故障不得漏成 HTTP 500 ---
def _http_status_error(status: int, url: str) -> Exception:
    """构造真实的 ``httpx.HTTPStatusError``（走 ``raise_for_status``，不是手搓异常）。"""
    import httpx

    request = httpx.Request("GET", url)
    response = httpx.Response(status, json={"message": f"docker api {status}"}, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:  # noqa: PERF203 - 就是要这个异常
        return exc
    raise AssertionError(f"HTTP {status} 未抛出 HTTPStatusError")


class InspectFailingBackend(NoopBackend):
    """inspect 抛指定异常，用来模拟「目标容器名/后端配错」的真实故障。"""

    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    async def inspect(self, container: str):  # noqa: ANN201 - 测试替身
        raise self.exc


def _service_with(backend, *, container: str = "flash-agent-runtime"):
    from node.supervisor import Supervisor

    import node.service as node_service

    supervisor = Supervisor(
        SupervisorConfig(node_id="node-1", container=container, health_url="http://x/health"),
        backend,
    )
    return node_service.create_app(supervisor=supervisor, client=None)


@pytest.fixture()
def node_action_env(monkeypatch):
    monkeypatch.setenv("FA_NODE_ACTION_TOKEN", NODE_TEST_TOKEN)
    monkeypatch.setenv("FA_NODE_ID", "node-1")
    monkeypatch.delenv("FA_NODE_RUNTIME_ID", raising=False)
    monkeypatch.delenv("FA_NODE_VERIFY_LABELS", raising=False)
    return {"X-Node-Token": NODE_TEST_TOKEN}


def test_node_action_inspect_404_is_command_rejected_not_500(node_action_env) -> None:
    """容器名配错（Docker inspect 404）→ 400 COMMAND_REJECTED；**不得**是 500。"""
    from fastapi.testclient import TestClient

    backend = InspectFailingBackend(
        _http_status_error(404, "https://docker:2376/containers/flash-agent-runtime/json")
    )
    app = _service_with(backend)
    # raise_server_exceptions=False：500 会以响应形式返回，否则断言 "不是 500" 无从谈起
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/actions/restart", headers=node_action_env)

    assert response.status_code != 500, response.text
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "COMMAND_REJECTED"
    assert "目标容器不存在" in body["error"]["message"]
    assert "FA_NODE_RUNTIME_CONTAINER" in body["error"]["message"]
    # fail-closed：无法校验归属就不执行任何容器动作
    assert backend.calls == []


def test_node_action_inspect_connect_error_is_backend_unavailable(node_action_env) -> None:
    """连接/TLS 类故障 → 503 BACKEND_UNAVAILABLE（不是 500，也不是 400）。"""
    import httpx
    from fastapi.testclient import TestClient

    backend = InspectFailingBackend(
        httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed",
            request=httpx.Request("GET", "https://docker:2376/containers/x/json"),
        )
    )
    app = _service_with(backend)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/actions/restart", headers=node_action_env)

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "BACKEND_UNAVAILABLE"
    assert backend.calls == []


async def test_docker_backend_inspect_404_maps_to_command_rejected() -> None:
    """真实 ``DockerApiBackend.inspect``（MockTransport 返回 404）+ 归属校验入口的端到端映射。"""
    import httpx

    from node.ownership import ensure_container_owned

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "No such container: flash-agent-runtime"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = DockerApiBackend("https://docker:2376", client=http_client)
    with pytest.raises(CommandRejected):
        await ensure_container_owned(backend, "flash-agent-runtime", node_id="node-1")
    await http_client.aclose()


async def test_docker_backend_inspect_transport_failure_maps_to_backend_unavailable() -> None:
    import httpx

    from node.ownership import ensure_container_owned

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = DockerApiBackend("https://docker:2376", client=http_client)
    with pytest.raises(BackendUnavailable):
        await ensure_container_owned(backend, "flash-agent-runtime", node_id="node-1")
    await http_client.aclose()
