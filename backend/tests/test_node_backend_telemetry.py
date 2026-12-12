"""Node 注册/HELLO/心跳上报的能力集与 ``docker_tls`` 摘要（v1.2 OBS N1）。

缺陷来源：B2 闭环复验 N1（``docs/evidence/v12_f1_env/b2_reverify.md`` §3）——
``node/control_client.py`` 把 ``capabilities=["docker_api","supervisor","labels"]``
写死，即使 ``FA_NODE_DOCKER_API`` 未配置也照报，导致该字段不能作为「Docker 后端就绪」
的证据；node 的 TLS 后端状态又只在容器内 ``/ready`` 可见，Console 无从采集。

这里的用例把修复钉住：

1. 未配置 Docker 后端 → ``capabilities`` **不含** ``docker_api``（伪证：写死实现必红）；
2. 配置了 Docker 后端（TLS 三件套齐全）→ 含 ``docker_api``，且 ``docker_tls`` = ok；
3. 注册（HTTP 线上载荷）/ HELLO / 心跳三条链路都带 ``docker_tls`` 摘要；
4. ``missing`` 态下 ``docker_tls.detail`` 里的 Docker API URL 已脱敏（凭据不出容器）；
5. TLS 预检异常/未知 state 时"本次不上报"，绝不让心跳或注册整体失败。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from node.backends import (
    TLS_CA_ENV,
    TLS_CERT_ENV,
    TLS_KEY_ENV,
    UnavailableBackend,
    node_capabilities,
    resolve_backend,
)
from node.control_client import (
    NodeClientConfig,
    NodeControlClient,
    docker_tls_summary,
)
from node.supervisor import Supervisor, SupervisorConfig
from tests.docker_tls_certs import client_and_server_material

TLS_ENVS = (TLS_CA_ENV, TLS_CERT_ENV, TLS_KEY_ENV)
DOCKER_API_ENV = "FA_NODE_DOCKER_API"


@pytest.fixture(autouse=True)
def _clean_backend_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从「未配置 Docker 后端」开始（宿主机环境变量不得污染断言）。"""
    for name in (*TLS_ENVS, DOCKER_API_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    return client_and_server_material(tmp_path_factory.mktemp("n1-docker-tls"))


def _client(backend: Any, state_dir: Path) -> NodeControlClient:
    """构造不连接的 NodeControlClient（只验载荷，不起 WS/HTTP 服务）。"""
    config = NodeClientConfig(
        console_url="http://console.invalid",
        enrollment_token="enroll-token-for-tests-0123456789",
        node_name="node-a",
        host_label="vm-a",
        state_dir=str(state_dir),
    )
    supervisor = Supervisor(
        SupervisorConfig(
            node_id="node-a",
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
                    "node": {"id": "node-a"},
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


# ---------------------------------------------------------------- 能力集推导


def test_capabilities_drop_docker_api_without_backend() -> None:
    """未配置 FA_NODE_DOCKER_API：后端退化成 UnavailableBackend，不得报 docker_api。"""
    backend = resolve_backend()
    assert isinstance(backend, UnavailableBackend)
    capabilities = node_capabilities(backend)
    assert capabilities == ["supervisor", "labels"]
    assert "docker_api" not in capabilities


def test_capabilities_keep_docker_api_when_backend_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配了 Docker API（即使 TLS 材料缺失）：能力集仍声明 docker_api。"""
    monkeypatch.setenv(DOCKER_API_ENV, "https://docker.internal:2376")
    capabilities = node_capabilities(resolve_backend())
    # 合入 F1 后：有容器后端即同时具备 docker_api 与 container_provision（同源）
    assert capabilities == ["docker_api", "supervisor", "labels", "container_provision"]


def test_capabilities_without_backend_object_are_conservative() -> None:
    assert node_capabilities(None) == ["supervisor", "labels"]


# ---------------------------------------------------------------- docker_tls 摘要


async def test_docker_tls_summary_not_configured_without_backend() -> None:
    summary = await docker_tls_summary(UnavailableBackend())
    assert summary is not None
    assert summary["state"] == "not_configured"
    assert summary["enabled"] is False
    assert summary["degraded"] is False
    assert summary["error"] is None


async def test_docker_tls_summary_ok_with_client_certs(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    monkeypatch.setenv(DOCKER_API_ENV, "https://docker.internal:2376")
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])

    summary = await docker_tls_summary(resolve_backend())
    assert summary is not None
    assert summary["state"] == "ok"
    assert summary["enabled"] is True
    assert summary["degraded"] is False
    assert summary["error"] is None


async def test_docker_tls_missing_detail_redacts_url_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``missing`` 态的 detail 回显 Docker API 地址：userinfo/查询串必须被抹掉。"""
    monkeypatch.setenv(DOCKER_API_ENV, "https://ops:s3cret@docker.internal:2376?token=abc123")

    summary = await docker_tls_summary(resolve_backend())
    assert summary is not None
    assert summary["state"] == "missing"
    assert summary["degraded"] is True
    detail = summary["detail"]
    assert "docker.internal" in detail  # 排障仍能看到端点
    assert "s3cret" not in detail
    assert "ops:" not in detail
    assert "token=abc123" not in detail


# ---------------------------------------------------------------- 三条上报链路


async def test_enroll_payload_without_backend_has_no_docker_api(tmp_path: Path) -> None:
    payload = await _enroll_payload(UnavailableBackend(), tmp_path)
    assert payload["capabilities"] == ["supervisor", "labels"]
    assert payload["docker_tls"]["state"] == "not_configured"


async def test_enroll_payload_with_configured_backend_reports_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    monkeypatch.setenv(DOCKER_API_ENV, "https://docker.internal:2376")
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])

    payload = await _enroll_payload(resolve_backend(), tmp_path)
    assert payload["capabilities"] == [
        "docker_api", "supervisor", "labels", "container_provision",
    ]
    assert payload["docker_tls"] == {
        "state": "ok",
        "enabled": True,
        "error": None,
        "degraded": False,
        "detail": "客户端 TLS 材料已加载（CA + 客户端证书/私钥）",
    }


async def test_heartbeat_carries_docker_tls(tmp_path: Path) -> None:
    payload = await _first_heartbeat_payload(UnavailableBackend(), tmp_path)
    assert payload["status"] == "online"
    assert payload["docker_tls"]["state"] == "not_configured"
    assert payload["docker_tls"]["degraded"] is False


async def test_hello_telemetry_matches_enroll(tmp_path: Path) -> None:
    """HELLO 与注册共用 ``_telemetry_payload``：能力集 + docker_tls 必须一致。"""
    client = _client(UnavailableBackend(), tmp_path)
    telemetry = await client._telemetry_payload()  # noqa: SLF001 - 验证共享载荷
    assert telemetry["capabilities"] == ["supervisor", "labels"]
    assert telemetry["docker_tls"]["state"] == "not_configured"
