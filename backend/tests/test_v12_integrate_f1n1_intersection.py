"""v1.2 F1 × N1 交集：同一 Node 既上报容器后端遥测，又声明 provisioning 能力。

合并背景
--------
两条独立开发线各自改了 ``node/control_client.py`` 与 ``node/backends.py``：

- **N1（OBS）**：``capabilities`` 按**真实后端**动态推导（未配 ``FA_NODE_DOCKER_API``
  的开发态 Node 不得照报 ``docker_api``），并新增 ``docker_tls`` 摘要（注册 / HELLO /
  心跳 / ``/ready`` 四处同源）。
- **F1（provisioning）**：Node 必须声明 ``container_provision``，Console 才会下发
  ``provision``/``deprovision``（旧 Node → ``NODE_PROVISION_UNSUPPORTED`` 人工回退）。

单独看都对，合起来必须满足**组合语义**（本文件钉住，防两侧任意一边被回退）：

1. 配了容器后端 → ``capabilities`` 同时含 ``docker_api`` 与 ``container_provision``，
   **且**同一次上报里带 ``docker_tls`` 摘要（state=ok）；
2. 没配容器后端 → 两者**同时消失**（不允许「能 provisioning 但连不了 Docker API」
   的自相矛盾声明，否则 Console 会把 provision 派给一个必然失败的 Node），
   ``docker_tls.state`` = ``not_configured``；
3. 注册（HTTP 线上载荷）/ HELLO / 心跳三条链路的 ``capabilities`` 完全一致；
4. Console 侧闸门（``provision_service.ensure_node_ready``）读落库 JSON：
   上报含 ``container_provision`` → 放行；不含 → 400 ``NODE_PROVISION_UNSUPPORTED``。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from console.services import provision_service
from node.backends import (
    TLS_CA_ENV,
    TLS_CERT_ENV,
    TLS_KEY_ENV,
    UnavailableBackend,
    node_capabilities,
    resolve_backend,
)
from node.control_client import NodeClientConfig, NodeControlClient
from node.provisioner import Provisioner
from node.runtime_registry import RuntimeRegistry
from node.supervisor import Supervisor, SupervisorConfig
from shared.protocols import provisioning as provisioning_protocol
from tests.docker_tls_certs import client_and_server_material

DOCKER_API_ENV = "FA_NODE_DOCKER_API"
TLS_ENVS = (TLS_CA_ENV, TLS_CERT_ENV, TLS_KEY_ENV)
CAPABILITY = provisioning_protocol.CAPABILITY_CONTAINER_PROVISION


@pytest.fixture(autouse=True)
def _clean_backend_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例从「未配置 Docker 后端」开始，宿主机环境变量不得污染断言。"""
    for name in (*TLS_ENVS, DOCKER_API_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    return client_and_server_material(tmp_path_factory.mktemp("f1n1-docker-tls"))


def _configure_docker(monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]) -> None:
    monkeypatch.setenv(DOCKER_API_ENV, "https://docker.internal:2376")
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])


def _client(backend: Any, state_dir: Path) -> NodeControlClient:
    """不连接的 NodeControlClient（只验载荷：不起 WS / HTTP 服务、不碰真 Docker）。"""
    config = NodeClientConfig(
        console_url="http://console.invalid",
        enrollment_token="enroll-token-for-tests-0123456789",
        node_name="node-f1n1",
        host_label="vm-f1n1",
        state_dir=str(state_dir),
    )
    supervisor = Supervisor(
        SupervisorConfig(
            node_id="node-f1n1",
            container="fa-runtime-1",
            health_url="http://runtime.invalid/health",
        ),
        backend,
    )
    return NodeControlClient(config, supervisor=supervisor, backend=backend)


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 201) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


class _RecordingHttpClient:
    """记录注册请求体的 httpx.AsyncClient 替身。"""

    def __init__(self, captured: dict[str, Any], **_: Any) -> None:
        self._captured = captured

    async def __aenter__(self) -> "_RecordingHttpClient":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, json: Any = None) -> _FakeResponse:  # noqa: A002
        self._captured["url"] = url
        self._captured["json"] = json
        return _FakeResponse(
            {
                "data": {
                    "node": {"id": "node-f1n1"},
                    "device_credential": {"device_credential": "dev-credential-value"},
                }
            }
        )


async def _enroll_payload(backend: Any, state_dir: Path) -> dict[str, Any]:
    client = _client(backend, state_dir)
    captured: dict[str, Any] = {}
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(httpx, "AsyncClient", lambda **kw: _RecordingHttpClient(captured, **kw))
        await client._ensure_enrolled()  # noqa: SLF001 - 直接验证注册载荷
    assert captured["url"].endswith("/api/v1/enroll/node")
    return captured["json"]


async def _first_heartbeat_payload(backend: Any, state_dir: Path) -> dict[str, Any]:
    client = _client(backend, state_dir)
    sent: list[Any] = []

    async def _capture(ws: Any, envelope: Any) -> None:  # noqa: ANN401 - 替身
        sent.append(envelope)

    client._send = _capture  # type: ignore[method-assign]  # noqa: SLF001 - 只验载荷
    task = asyncio.create_task(client._heartbeat_loop(object(), 0.01))  # noqa: SLF001
    try:
        for _ in range(500):
            if sent:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert sent, "心跳循环没有发出任何消息"
    return sent[0].payload


# ---------------------------------------------------------------- 组合语义（能力集）


def test_configured_backend_reports_both_capabilities(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """配了 Docker 后端：``docker_api`` 与 ``container_provision`` 必须同时在。"""
    _configure_docker(monkeypatch, tls_material)
    capabilities = node_capabilities(resolve_backend())
    assert capabilities == ["docker_api", "supervisor", "labels", CAPABILITY]
    assert "docker_api" in capabilities
    assert CAPABILITY in capabilities


def test_unconfigured_backend_reports_neither_capability() -> None:
    """没配 Docker 后端：两个能力**同时**消失（不允许自相矛盾的能力声明）。"""
    backend = resolve_backend()
    assert isinstance(backend, UnavailableBackend)
    capabilities = node_capabilities(backend)
    assert capabilities == ["supervisor", "labels"]
    assert "docker_api" not in capabilities
    assert CAPABILITY not in capabilities


def test_capabilities_pair_is_atomic() -> None:
    """不变量：``container_provision`` 与 ``docker_api`` 在位/缺席完全同步。"""
    for backend in (None, UnavailableBackend()):
        capabilities = node_capabilities(backend)
        assert ("docker_api" in capabilities) is (CAPABILITY in capabilities)


# ---------------------------------------------------------------- 三条链路同源


async def test_enroll_reports_capabilities_with_docker_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """注册载荷：能力集同时含两者，且同一份载荷里有 docker_tls=ok 摘要。"""
    _configure_docker(monkeypatch, tls_material)
    payload = await _enroll_payload(resolve_backend(), tmp_path)
    assert payload["capabilities"] == ["docker_api", "supervisor", "labels", CAPABILITY]
    assert payload["docker_tls"]["state"] == "ok"
    assert payload["docker_tls"]["degraded"] is False


async def test_hello_and_heartbeat_share_capabilities_and_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """HELLO（``_telemetry_payload``）与心跳：能力集一致且都带 docker_tls。"""
    _configure_docker(monkeypatch, tls_material)
    backend = resolve_backend()
    client = _client(backend, tmp_path)
    hello_payload = await client._telemetry_payload()  # noqa: SLF001 - 共享载荷
    heartbeat = await _first_heartbeat_payload(backend, tmp_path)

    assert hello_payload["capabilities"] == heartbeat["capabilities"]
    assert hello_payload["capabilities"] == [
        "docker_api", "supervisor", "labels", CAPABILITY,
    ]
    for payload in (hello_payload, heartbeat):
        assert payload["docker_tls"]["state"] == "ok"
        assert payload["docker_tls"]["enabled"] is True


async def test_unconfigured_backend_reports_no_capabilities_anywhere(tmp_path: Path) -> None:
    """未配置时三条链路都不报能力，``docker_tls`` 只表达「未配置」不表达「degraded」。"""
    backend = UnavailableBackend()
    enroll = await _enroll_payload(backend, tmp_path)
    heartbeat = await _first_heartbeat_payload(backend, tmp_path)
    telemetry = await _client(backend, tmp_path)._telemetry_payload()  # noqa: SLF001
    for payload in (enroll, heartbeat, telemetry):
        assert payload["capabilities"] == ["supervisor", "labels"]
        assert payload["docker_tls"]["state"] == "not_configured"
        assert payload["docker_tls"]["degraded"] is False


# ---------------------------------------------------------------- 同一对象承载两条线


def test_one_client_carries_provisioning_and_telemetry(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str], tmp_path: Path
) -> None:
    """同一个 NodeControlClient 既管 provisioning（provisioner/注册表）又报遥测。"""
    _configure_docker(monkeypatch, tls_material)
    backend = resolve_backend()
    client = _client(backend, tmp_path)
    assert isinstance(client.provisioner, Provisioner)
    assert isinstance(client.registry, RuntimeRegistry)
    # 能力协商用的就是这个对象上的 backend：两条线不会各报一套
    assert CAPABILITY in node_capabilities(client.backend)
    assert provisioning_protocol.supports_capability(
        node_capabilities(client.backend), CAPABILITY
    )


# ---------------------------------------------------------------- Console 侧闸门


def test_console_gate_accepts_capabilities_reported_by_configured_node(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """Console 读落库 JSON：配了后端的 Node 上报 → 放行 provisioning。"""
    _configure_docker(monkeypatch, tls_material)
    reported = node_capabilities(resolve_backend())
    node = SimpleNamespace(
        id="node-f1n1", status="online", capabilities_json=json.dumps(reported)
    )
    assert provision_service.ensure_node_ready(node) is node
    assert CAPABILITY in provision_service.node_capabilities(node)


def test_console_gate_rejects_node_without_container_provision() -> None:
    """未配置后端的 Node（或旧 Node）→ 400 NODE_PROVISION_UNSUPPORTED（人工回退）。"""
    reported = node_capabilities(UnavailableBackend())
    node = SimpleNamespace(
        id="node-old", status="online", capabilities_json=json.dumps(reported)
    )
    with pytest.raises(provision_service.ApiError) as excinfo:
        provision_service.ensure_node_ready(node)
    assert excinfo.value.code == "NODE_PROVISION_UNSUPPORTED"
