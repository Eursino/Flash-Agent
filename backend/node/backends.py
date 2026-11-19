"""C-04：镜像升级 / 容器重建 / 回滚的受限容器动作。

安全约束（与 C-02 一致）：

- 只接受**受限镜像引用**（固定 tag 或 digest，禁止 ``latest``、禁止任意字符串）；
- 不挂载 docker.sock：Docker API over TCP；
- 重建/升级保留数据卷（Binds/Volumes 原样复制），旧容器改名保留以便回滚；
- 失败自动回滚镜像并恢复旧容器，仍失败则 ``reconcile_required``（不谎报成功）。
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

from shared.protocols.images import IMAGE_PATTERN, ImageRejected, validate_image


class BackendUnavailable(RuntimeError):
    """容器执行后端不可用（未配置 Docker API / 配置非法）。"""


class RecreateFailed(RuntimeError):
    """重建失败；``info`` 携带旧容器/镜像与数据卷，供 Supervisor 回滚使用。"""

    def __init__(self, message: str, *, info: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.info: dict[str, Any] = dict(info or {})


def normalize_docker_api_url(base_url: str) -> str:
    """M-10：Docker API 必须走 TLS，明文 TCP 一律拒绝。

    - ``unix:`` / 任何 ``docker.sock``：拒绝（等价于交出宿主 root）；
    - ``tcp://host:2376``：规范化成 ``https://host:2376``（DOCKER_HOST 习惯写法）；
    - ``https://...``：放行；
    - 其它（``http://``、裸 host）：拒绝 —— 明文 Docker API 可被任意中间人接管容器。
    """
    raw = (base_url or "").strip()
    if not raw:
        raise BackendUnavailable("未配置 Docker API 地址")
    if raw.startswith("unix:") or "docker.sock" in raw:
        raise BackendUnavailable(
            "禁止使用 docker.sock；请配置 Docker API over TLS (DOCKER_HOST=tcp://host:2376)"
        )
    if raw.startswith("tcp://"):
        raw = "https://" + raw[len("tcp://"):]
    if not raw.startswith("https://"):
        raise BackendUnavailable(
            "Docker API 必须使用 TLS（https:// 或 tcp://host:2376）；拒绝明文 http:// 连接"
        )
    return raw.rstrip("/")

__all__ = [
    "BackendUnavailable", "RecreateFailed", "DockerApiBackend", "NoopBackend",
    "UnavailableBackend", "IMAGE_PATTERN", "ImageRejected", "validate_image",
    "resolve_backend", "build_backend_from_env", "normalize_docker_api_url",
]


class DockerApiBackend:
    """Docker Engine HTTP API 的最小封装（stop/start/inspect/recreate/rollback）。"""

    def __init__(self, base_url: str, *, timeout_seconds: float = 30.0,
                 client: httpx.AsyncClient | None = None) -> None:
        self.base_url = normalize_docker_api_url(base_url)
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

    # --- C-04 ---
    async def recreate(
        self, container: str, image: str | None = None, *, preserve_volumes: bool = True
    ) -> dict[str, Any]:
        """用同一份配置（含 Binds/Volumes）重建容器；旧容器保留用于回滚。"""
        detail = await self.inspect(container)
        config = detail.get("Config") or {}
        host_config = detail.get("HostConfig") or {}
        current_image = detail.get("Image") or config.get("Image") or ""
        target_image = validate_image(image) if image else current_image
        volumes = host_config.get("Binds") or []
        suffix = time.strftime("%Y%m%d%H%M%S", time.gmtime())
        previous_name = f"{container}-prev-{suffix}"
        await self._post(f"/containers/{container}/rename?name={previous_name}")
        create_body = {
            "Image": target_image,
            "Env": config.get("Env") or [],
            "Cmd": config.get("Cmd") or [],
            "Entrypoint": config.get("Entrypoint"),
            "Labels": config.get("Labels") or {},
            "ExposedPorts": config.get("ExposedPorts") or {},
            "HostConfig": {
                "Binds": volumes if preserve_volumes else [],
                "PortBindings": host_config.get("PortBindings") or {},
                "RestartPolicy": host_config.get("RestartPolicy") or {"Name": "unless-stopped"},
                "Memory": host_config.get("Memory") or 0,
                "NanoCpus": host_config.get("NanoCpus") or 0,
                "NetworkMode": host_config.get("NetworkMode") or "default",
            },
        }
        response = await self._http().post(
            f"{self.base_url}/containers/create?name={container}", json=create_body
        )
        if response.status_code >= 400:
            # 创建失败：恢复旧容器名并重启，保证服务不因升级失败而消失
            await self._post(f"/containers/{previous_name}/rename?name={container}")
            await self._post(f"/containers/{container}/start")
            raise RecreateFailed(
                f"重建容器失败: {response.status_code} {response.text[:200]}",
                info={
                    "previous_container": previous_name,
                    "previous_image": current_image,
                    "target_image": target_image,
                    "volumes": volumes,
                },
            )
        await self._post(f"/containers/{container}/start")
        return {
            "previous_container": previous_name,
            "previous_image": current_image,
            "target_image": target_image,
            "volumes": volumes,
        }

    async def rollback(
        self, container: str, *, previous_container: str, target_image: str | None = None
    ) -> dict[str, Any]:
        """停掉新容器、恢复旧容器（或按镜像重建），数据卷保持不变。"""
        if await self._exists(container):
            await self._post(f"/containers/{container}/stop?t=10")
        suffix = time.strftime("%Y%m%d%H%M%S", time.gmtime())
        if await self._exists(container):
            await self._post(f"/containers/{container}/rename?name={container}-failed-{suffix}")
        if previous_container and await self._exists(previous_container):
            await self._post(f"/containers/{previous_container}/rename?name={container}")
            await self._post(f"/containers/{container}/start")
            return {"restored_container": previous_container, "target_image": None}
        if target_image:
            await self.recreate(container, validate_image(target_image))
            return {"restored_container": None, "target_image": target_image}
        raise RuntimeError("没有可回滚的旧容器或镜像")

    async def _exists(self, container: str) -> bool:
        response = await self._http().get(f"{self.base_url}/containers/{container}/json")
        return response.status_code == 200


class NoopBackend:
    """开发/测试用：记录调用并模拟镜像/数据卷状态。"""

    def __init__(self, *, fail_recreate: bool = False, fail_restart: bool = False,
                 current_image: str = "flash-agent-runtime:0.1.0") -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.current_image = current_image
        self.volumes = ["fa_runtime_data:/data"]
        self.fail_recreate = fail_recreate
        self.fail_restart = fail_restart

    async def stop(self, container: str) -> None:
        self.calls.append(("stop", container, {}))

    async def start(self, container: str) -> None:
        self.calls.append(("start", container, {}))
        if self.fail_restart:
            raise RuntimeError("模拟 start 失败")

    async def recreate(self, container: str, image: str | None = None, *,
                       preserve_volumes: bool = True) -> dict[str, Any]:
        self.calls.append(("recreate", container, {"image": image,
                                                  "preserve_volumes": preserve_volumes}))
        previous_image = self.current_image
        if self.fail_recreate:
            raise RecreateFailed(
                "模拟 recreate 失败",
                info={
                    "previous_container": f"{container}-prev",
                    "previous_image": previous_image,
                    "target_image": image or previous_image,
                    "volumes": self.volumes if preserve_volumes else [],
                },
            )
        if image:
            self.current_image = image
        return {
            "previous_container": f"{container}-prev",
            "previous_image": previous_image,
            "target_image": self.current_image,
            "volumes": self.volumes if preserve_volumes else [],
        }

    async def rollback(self, container: str, *, previous_container: str | None = None,
                       target_image: str | None = None) -> dict[str, Any]:
        self.calls.append(("rollback", container,
                           {"previous_container": previous_container,
                            "target_image": target_image}))
        if target_image:
            self.current_image = target_image
        return {"restored_container": previous_container, "target_image": target_image}


class UnavailableBackend:
    """未配置容器执行后端时使用：健康探测可用，容器动作明确拒绝。"""

    async def stop(self, container: str) -> None:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝执行 stop")

    async def start(self, container: str) -> None:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝执行 start")

    async def recreate(self, container: str, image: str | None = None, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 recreate")

    async def rollback(self, container: str, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 rollback")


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
