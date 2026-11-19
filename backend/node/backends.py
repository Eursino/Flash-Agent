"""容器执行后端（不挂载 docker.sock）。

选择原则（C-02）：
- Runtime 容器**不挂载** /var/run/docker.sock（需求 §9.2）；
- Node 通过 Docker API over TCP（TLS）或受控的本地 agent 执行容器动作；
- 未配置后端时拒绝执行，而不是回退到本地 docker CLI。
"""

from __future__ import annotations

import os
from typing import Any

import httpx


class BackendUnavailable(RuntimeError):
    pass


class DockerApiBackend:
    """Docker Engine HTTP API 的最小封装（stop/start/health）。"""

    def __init__(self, base_url: str, *, timeout_seconds: float = 20.0,
                 client: httpx.AsyncClient | None = None) -> None:
        if base_url.startswith("unix:") or "docker.sock" in base_url:
            raise BackendUnavailable(
                "禁止使用 docker.sock；请配置 Docker API over TCP (DOCKER_HOST=tcp://...)"
            )
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._owns_client = client is None
        self.timeout_seconds = timeout_seconds

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def stop(self, container: str) -> None:
        await self._post(f"/containers/{container}/stop?t=10")

    async def start(self, container: str) -> None:
        await self._post(f"/containers/{container}/start")

    async def inspect(self, container: str) -> dict[str, Any]:
        response = await self._http().get(f"{self.base_url}/containers/{container}/json")
        response.raise_for_status()
        return response.json()

    async def _post(self, path: str) -> None:
        response = await self._http().post(f"{self.base_url}{path}")
        # Docker 在容器已停止/已启动时返回 304/409，视为幂等成功
        if response.status_code in (204, 304, 409):
            return
        response.raise_for_status()


class NoopBackend:
    """开发/测试用：只记录调用，不真正操作容器。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def stop(self, container: str) -> None:
        self.calls.append(("stop", container))

    async def start(self, container: str) -> None:
        self.calls.append(("start", container))


class UnavailableBackend:
    """未配置容器执行后端时使用：健康探测可用，容器动作明确拒绝。"""

    async def stop(self, container: str) -> None:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝执行 stop")

    async def start(self, container: str) -> None:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝执行 start")


def resolve_backend() -> Any:
    """按环境构造后端：配置了 Docker API 就用它，否则返回 UnavailableBackend。

    绝不隐式回退到 docker.sock / docker CLI（C-02 约束）。
    """
    host = os.environ.get("FA_NODE_DOCKER_API", "")
    if not host:
        return UnavailableBackend()
    return DockerApiBackend(host)


def build_backend_from_env() -> Any:
    host = os.environ.get("FA_NODE_DOCKER_API", "")
    if not host:
        raise BackendUnavailable(
            "未配置 FA_NODE_DOCKER_API（Docker API over TCP）；Supervisor 拒绝隐式使用 docker.sock"
        )
    return DockerApiBackend(host)
