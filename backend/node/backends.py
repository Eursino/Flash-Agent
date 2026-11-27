"""C-04：镜像升级 / 容器重建 / 回滚的受限容器动作。

安全约束（与 C-02 一致）：

- 只接受**受限镜像引用**（固定 tag 或 digest，禁止 ``latest``、禁止任意字符串）；
- 不挂载 docker.sock：Docker API over TCP；
- 重建/升级保留数据卷（Binds/Volumes 原样复制），旧容器改名保留以便回滚；
- 失败自动回滚镜像并恢复旧容器，仍失败则 ``reconcile_required``（不谎报成功）。
"""

from __future__ import annotations

import os
import ssl
import time
from dataclasses import dataclass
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


# --- Docker API 客户端 TLS（mTLS）--------------------------------------------
# 三个环境变量与 docker CLI 的 --tlscacert/--tlscert/--tlskey 等价：
#   FA_NODE_DOCKER_TLS_CA    CA 证书（verify 用它校验服务端）
#   FA_NODE_DOCKER_TLS_CERT  客户端证书（dockerd 要求 mTLS 时必填）
#   FA_NODE_DOCKER_TLS_KEY   客户端私钥（与证书成对）
TLS_CA_ENV = "FA_NODE_DOCKER_TLS_CA"
TLS_CERT_ENV = "FA_NODE_DOCKER_TLS_CERT"
TLS_KEY_ENV = "FA_NODE_DOCKER_TLS_KEY"

# /ready 暴露的 TLS 准备状态（见 ``docker_tls_report``）
TLS_STATE_OK = "ok"
TLS_STATE_MISSING = "missing"
TLS_STATE_ERROR = "error"
TLS_STATE_NOT_CONFIGURED = "not_configured"


def _env_path(name: str) -> str | None:
    raw = (os.environ.get(name) or "").strip()
    return raw or None


def _reject_key_password() -> str:
    """加密私钥的显式拒绝（MINOR-3）。

    ``ssl.SSLContext.load_cert_chain`` 对加密私钥会退回**交互式** ``Enter PEM pass
    phrase:`` 提示；Node 是非交互服务，提示要么挂住事件循环、要么以莫名的
    ``OSError(EINVAL)`` 收敛。这里显式抛错，把"私钥有口令"变成一个可读的配置错误。
    """
    raise BackendUnavailable(
        f"{TLS_KEY_ENV} 是加密私钥（需要 OpenSSL 口令）：Node 非交互运行，拒绝口令提示。"
        "请用 `openssl genrsa -out client-key.pem 4096` 生成无口令私钥（部署指南 04 章 §4.2.3）"
    )


@dataclass(frozen=True)
class DockerTlsConfig:
    """Docker API 客户端证书配置（全空 = 不启用客户端 TLS 参数，保持旧行为）。

    实现要点（踩过的坑见部署指南 04 章）：

    - 用 ``ssl.create_default_context(cafile=CA)`` 建上下文再由 httpx ``verify=ctx``，
      这样 CA 校验与客户端证书加载走同一份 SSLContext；
    - **不封顶 TLS 版本**：2026-11-24 在测试服务器（Docker 26.1.4）复测，TLS1.3 + 客户端
      证书协商成功（``negotiated=TLSv1.3``、``/_ping`` 200，Node 容器内 Python 3.13 /
      OpenSSL 3.5.7 亦同）。早前"TLS1.3 必失败"的真实原因是握手**没带客户端证书**
      （``TLSV13_ALERT_CERTIFICATE_REQUIRED``），不是协议不兼容，因此不再封顶；
    - 证书/私钥读取失败、加密私钥一律 ``BackendUnavailable``（fail-closed），不静默降级成无证书连接。
    """

    ca: str | None = None
    cert: str | None = None
    key: str | None = None

    @classmethod
    def from_env(cls) -> "DockerTlsConfig":
        return cls(
            ca=_env_path(TLS_CA_ENV),
            cert=_env_path(TLS_CERT_ENV),
            key=_env_path(TLS_KEY_ENV),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.ca or self.cert or self.key)

    def build_context(self) -> ssl.SSLContext | None:
        """构造客户端 SSLContext；未配置 TLS 时返回 ``None``（沿用 httpx 默认校验）。"""
        if not self.enabled:
            return None
        if bool(self.cert) != bool(self.key):
            raise BackendUnavailable(
                f"{TLS_CERT_ENV} 与 {TLS_KEY_ENV} 必须成对配置（只配其中一个无法做 mTLS）"
            )
        try:
            context = (
                ssl.create_default_context(cafile=self.ca)
                if self.ca
                else ssl.create_default_context()
            )
            if self.cert and self.key:
                # password 回调只在私钥**有口令**时被调用：显式拒绝，不进入交互式提示
                context.load_cert_chain(self.cert, self.key, password=_reject_key_password)
        except ssl.SSLError as exc:
            raise BackendUnavailable(f"Docker API 客户端 TLS 配置非法：{exc}") from exc
        except OSError as exc:
            raise BackendUnavailable(
                f"Docker API 客户端 TLS 证书读取失败（{exc}）；"
                "检查挂载路径与属主（容器以 uid 10001 运行，client-key.pem 必须对它可读）"
            ) from exc
        return context


__all__ = [
    "BackendUnavailable", "RecreateFailed", "DockerApiBackend", "NoopBackend",
    "UnavailableBackend", "IMAGE_PATTERN", "ImageRejected", "validate_image",
    "resolve_backend", "build_backend_from_env", "normalize_docker_api_url",
    "DockerTlsConfig", "TLS_CA_ENV", "TLS_CERT_ENV", "TLS_KEY_ENV",
    "TLS_STATE_OK", "TLS_STATE_MISSING", "TLS_STATE_ERROR", "TLS_STATE_NOT_CONFIGURED",
    "DOCKER_TLS_STATES", "docker_tls_report", "node_capabilities",
]

#: ``state`` 的完整枚举（``/ready``、注册/心跳上报、Console 出参共用同一口径）。
DOCKER_TLS_STATES: tuple[str, ...] = (
    TLS_STATE_OK, TLS_STATE_NOT_CONFIGURED, TLS_STATE_MISSING, TLS_STATE_ERROR,
)


def node_capabilities(backend: Any) -> list[str]:
    """本 Node **真实具备**的能力集（``capabilities`` 声明的唯一事实源，v1.2 OBS N1）。

    修复前 ``node/control_client.py`` 把 ``["docker_api", "supervisor", "labels"]``
    写死：没配 ``FA_NODE_DOCKER_API`` 的开发态 Node 也照报 ``docker_api``，
    于是该字段根本不能作为「容器后端就绪」的证据（B2 复验 N1）。

    现在 ``docker_api`` 只在后端**确实能执行容器动作**时上报 —— 即
    ``resolve_backend()`` 没有退化成 ``UnavailableBackend``。TLS 材料是否就绪
    **不参与**能力判定：配了 Docker API 但证书缺/坏时仍报 ``docker_api``，
    「就绪度」由同一份遥测里的 ``docker_tls.state/degraded`` 表达
    （``missing``/``error`` = 动作会 503），两者合起来才是完整证据。
    """
    capabilities = ["supervisor", "labels"]
    if backend is not None and not isinstance(backend, UnavailableBackend):
        capabilities.insert(0, "docker_api")
    return capabilities


def docker_tls_report(backend: Any) -> dict[str, Any]:
    """Docker API 客户端 TLS 的**准备状态**（``/ready`` 用，永不抛异常）。

    MINOR-2：TLS 材料错误不再只在首个容器动作暴露 —— 启动时与 ``/ready`` 都显式报告。
    ``state`` 取值：

    - ``ok``：三件套可用、``SSLContext`` 构造成功（并已缓存，后续请求不再读盘）；
    - ``missing``：配了 ``FA_NODE_DOCKER_API`` 但三个 TLS 变量全空 —— Docker 26 的
      ``--tls`` 要求客户端证书，容器动作预计 503（配置缺失，不是静默降级）；
    - ``error``：三件套配了但材料不可用（缺文件/半套/加密私钥/证书与私钥不匹配…），
      动作 fail-closed 503；
    - ``not_configured``：连 Docker API 都没配（开发态 ``UnavailableBackend``），不涉及 TLS。
    """
    probe = getattr(backend, "tls_report", None)
    if probe is None:
        return {
            "state": TLS_STATE_NOT_CONFIGURED,
            "enabled": False,
            "error": None,
            "degraded": False,
            "detail": "未配置容器执行后端（FA_NODE_DOCKER_API），容器动作会 503",
        }
    return probe()


class DockerApiBackend:
    """Docker Engine HTTP API 的最小封装（stop/start/inspect/recreate/rollback）。"""

    def __init__(self, base_url: str, *, timeout_seconds: float = 30.0,
                 client: httpx.AsyncClient | None = None,
                 tls: DockerTlsConfig | None = None) -> None:
        self.base_url = normalize_docker_api_url(base_url)
        self._client = client
        self._owns_client = client is None
        self.timeout_seconds = timeout_seconds
        self.tls = tls or DockerTlsConfig()
        # MINOR-2/3：SSLContext 只构造一次（成功的上下文缓存复用，避免每请求同步读盘/解私钥）
        self._context: ssl.SSLContext | None = None
        self._context_ready = False

    def build_context_once(self) -> ssl.SSLContext | None:
        """构造并缓存客户端 SSLContext（幂等）。

        - 成功（含"未配置 TLS → ``None``"）后不再读盘，后续请求零 I/O；
        - 失败不缓存（只有成功的上下文才缓存），下次调用会重试：运维就地修好
          挂载/权限后 ``/ready`` 与容器动作能自愈，不必重启进程。
        """
        if self._context_ready:
            return self._context
        context = self.tls.build_context()
        self._context = context
        self._context_ready = True
        return context

    def tls_report(self) -> dict[str, Any]:
        """TLS 准备状态（供 ``docker_tls_report`` / ``/ready`` 使用，永不抛异常）。"""
        if not self.tls.enabled:
            return {
                "state": TLS_STATE_MISSING,
                "enabled": False,
                "error": None,
                "degraded": True,
                "detail": (
                    f"已配置 FA_NODE_DOCKER_API={self.base_url} 但未配置 "
                    f"{TLS_CA_ENV}/{TLS_CERT_ENV}/{TLS_KEY_ENV}：Docker 26 的 --tls 要求"
                    "客户端证书，容器动作会 503（见部署指南 04 章 §4.3）"
                ),
            }
        try:
            self.build_context_once()
        except BackendUnavailable as exc:
            return {
                "state": TLS_STATE_ERROR,
                "enabled": True,
                "error": str(exc),
                "degraded": True,
                "detail": "Docker API 客户端 TLS 材料不可用（fail-closed，容器动作会 503）",
            }
        return {
            "state": TLS_STATE_OK,
            "enabled": True,
            "error": None,
            "degraded": False,
            "detail": "客户端 TLS 材料已加载（CA + 客户端证书/私钥）",
        }

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            context = self.build_context_once()
            kwargs: dict[str, Any] = {"timeout": self.timeout_seconds}
            if context is not None:
                # httpx 0.28 支持 verify=<SSLContext>：CA 校验 + 客户端证书都由它承载
                kwargs["verify"] = context
            self._client = httpx.AsyncClient(**kwargs)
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
    TLS 客户端证书三件套（``FA_NODE_DOCKER_TLS_CA/CERT/KEY``）未配置时保持旧行为。
    """
    host = os.environ.get("FA_NODE_DOCKER_API", "")
    if not host:
        return UnavailableBackend()
    return DockerApiBackend(host, tls=DockerTlsConfig.from_env())


def build_backend_from_env() -> Any:
    host = os.environ.get("FA_NODE_DOCKER_API", "")
    if not host:
        raise BackendUnavailable(
            "未配置 FA_NODE_DOCKER_API（Docker API over TCP）；Supervisor 拒绝隐式使用 docker.sock"
        )
    return DockerApiBackend(host, tls=DockerTlsConfig.from_env())
