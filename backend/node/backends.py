"""C-04：镜像升级 / 容器重建 / 回滚的受限容器动作。

安全约束（与 C-02 一致）：

- 只接受**受限镜像引用**（固定 tag 或 digest，禁止 ``latest``、禁止任意字符串）；
- 不挂载 docker.sock：Docker API over TCP；
- 重建/升级保留数据卷（Binds/Volumes 原样复制），旧容器改名保留以便回滚；
- 失败自动回滚镜像并恢复旧容器，仍失败则 ``reconcile_required``（不谎报成功）。
"""

from __future__ import annotations

import json
import os
import ssl
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from node.container_spec import (
    CODE_CONTAINER_REMOVE_FAILED,
    CODE_CREATE_FAILED,
    CODE_IMAGE_NOT_PRESENT,
    CODE_IMAGE_PULL_FAILED,
    CODE_IMAGE_REJECTED,
    CODE_VOLUME_INIT_FAILED,
    CODE_VOLUME_OP_FAILED,
    DEFAULT_OWNER,
    LABEL_PROVISIONED_BY,
    PROVISIONED_BY_VALUE,
    PULL_POLICY_IF_NOT_PRESENT,
    PULL_POLICY_NEVER,
    ContainerSpec,
    ProvisionFailed,
    ProvisionPolicy,
    ProvisionRejected,
    build_init_owner_body,
    ensure_image_allowed,
    ensure_provisioning_enabled,
    normalize_container_spec,
    normalize_pull_policy,
    split_image_ref,
    validate_container_name,
    validate_labels,
    validate_volume_name,
)
from shared.protocols.images import IMAGE_PATTERN, ImageRejected, validate_image
from shared.protocols.provisioning import (
    CAPABILITY_CONTAINER_PROVISION,
    NODE_BASE_CAPABILITIES,
)

#: 受管 Runtime 容器的归属 Label（与 ``node/ownership.py::LABEL_MANAGED`` 同值）。
#: 这里不 import ownership，避免 ``backends ← ownership`` 的反向依赖成环。
MANAGED_CONTAINER_LABEL = "com.flashagent.managed"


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
    # v1.2 F1 W2-2：D14 容器能力（create/remove/卷/init_owner/pull 策略/白名单）
    "ProvisionPolicy", "ProvisionRejected", "ProvisionFailed", "ContainerSpec",
    "PULL_POLICY_NEVER", "PULL_POLICY_IF_NOT_PRESENT", "PULL_POLICY_ALWAYS",
    "normalize_pull_policy", "ensure_image_allowed", "normalize_container_spec",
    "build_init_owner_body", "split_image_ref",
    # v1.2 F1 W2-3：容量统计（受管容器清单）
    "MANAGED_CONTAINER_LABEL",
]

#: ``state`` 的完整枚举（``/ready``、注册/心跳上报、Console 出参共用同一口径）。
DOCKER_TLS_STATES: tuple[str, ...] = (
    TLS_STATE_OK, TLS_STATE_NOT_CONFIGURED, TLS_STATE_MISSING, TLS_STATE_ERROR,
)


def node_capabilities(backend: Any) -> list[str]:
    """本 Node **真实具备**的能力集（``capabilities`` 声明的唯一事实源）。

    修复前 ``node/control_client.py`` 把 ``["docker_api", "supervisor", "labels"]``
    写死：没配 ``FA_NODE_DOCKER_API`` 的开发态 Node 也照报 ``docker_api``，
    于是该字段根本不能作为「容器后端就绪」的证据（B2 复验 N1）。

    现在 ``docker_api`` 只在后端**确实能执行容器动作**时上报 —— 即
    ``resolve_backend()`` 没有退化成 ``UnavailableBackend``。TLS 材料是否就绪
    **不参与**能力判定：配了 Docker API 但证书缺/坏时仍报 ``docker_api``，
    「就绪度」由同一份遥测里的 ``docker_tls.state/degraded`` 表达
    （``missing``/``error`` = 动作会 503），两者合起来才是完整证据。

    v1.2 F1（合入后）：能力集同时承载「本 Node 能否自动 provisioning」——
    ``container_provision`` 与 ``docker_api`` **同源**（同一条件：后端不是
    ``UnavailableBackend``）。没有容器后端的 Node 既不能建容器也不能 provisioning，
    两者必须一起出现/一起消失，否则 Console 会向一个不可能成功的 Node 下发 provision。
    策略面（镜像前缀白名单 / 网络白名单 / pull 策略）由 ``ProvisionPolicy`` 在动作时
    fail-closed 执行，这里不做策略裁剪：``container_provision`` 表示「有能力」，
    不表示「任何镜像都被允许」。
    """
    capabilities = [item for item in NODE_BASE_CAPABILITIES if item != "docker_api"]
    if backend is not None and not isinstance(backend, UnavailableBackend):
        capabilities.insert(0, "docker_api")
        capabilities.append(CAPABILITY_CONTAINER_PROVISION)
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
    """Docker Engine HTTP API 的最小封装。

    v1.1 已有：stop/start/inspect/recreate/rollback；
    v1.2 F1 W2-2 新增（D14 预构建模型）：image_present/pull_image/create_container/
    remove_container/ensure_volume/remove_volume/init_owner。
    """

    def __init__(self, base_url: str, *, timeout_seconds: float = 30.0,
                 client: httpx.AsyncClient | None = None,
                 tls: DockerTlsConfig | None = None,
                 policy: ProvisionPolicy | None = None,
                 pull_timeout_seconds: float = 300.0,
                 init_timeout_seconds: float = 120.0) -> None:
        self.base_url = normalize_docker_api_url(base_url)
        self._client = client
        self._owns_client = client is None
        self.timeout_seconds = timeout_seconds
        self.tls = tls or DockerTlsConfig()
        # 白名单策略：直连构造时默认空镜像前缀（= 拒绝 provisioning），生产由
        # ``resolve_backend`` 用 ``ProvisionPolicy.from_env()`` 注入。
        self.policy = policy or ProvisionPolicy()
        self.pull_timeout_seconds = pull_timeout_seconds
        self.init_timeout_seconds = init_timeout_seconds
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

    # --- v1.2 F1 W2-2：D14 预构建模型（create / remove / 卷 / init_owner / pull 策略）---
    def _container_path(self, container: str) -> str:
        return f"/containers/{quote(container, safe='')}"

    @staticmethod
    def _short_body(response: httpx.Response, limit: int = 200) -> str:
        try:
            text = response.text
        except Exception:  # pragma: no cover - httpx 读取失败时不影响错误语义
            text = ""
        return text[:limit].replace("\n", " ")

    @staticmethod
    def _json_payload(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    async def image_present(self, image: str) -> bool:
        """本地镜像是否存在（``GET /images/{ref}/json``）；404 = 不存在。"""
        try:
            ref = validate_image(image)
        except ValueError as exc:
            raise ProvisionRejected(CODE_IMAGE_REJECTED, str(exc)) from exc
        response = await self._http().get(f"{self.base_url}/images/{quote(ref, safe='')}/json")
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        raise ProvisionFailed(
            CODE_IMAGE_PULL_FAILED,
            f"镜像查询失败: {response.status_code} {self._short_body(response)}",
        )

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        """列出本机受管 Runtime 容器（``com.flashagent.managed=true``）。

        v1.2 F1 W2-3：容量闸（``FA_NODE_MAX_RUNTIMES``）的数据源。只读、只按归属
        Label 过滤；``W2-4`` 的 Runtime 注册表可改为注入 ``capacity_source``。
        """
        response = await self._http().get(
            f"{self.base_url}/containers/json",
            params={
                "all": "1",
                "filters": json.dumps({"label": [f"{MANAGED_CONTAINER_LABEL}=true"]}),
            },
        )
        response.raise_for_status()
        payload = response.json()
        return (
            [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, list)
            else []
        )

    async def pull_image(
        self, image: str, *, policy: ProvisionPolicy | None = None
    ) -> dict[str, Any]:
        """按 ``image_pull_policy`` 处理镜像（D14：默认 ``Never``，本地预构建镜像）。

        - ``Never``（默认）：只校验本地存在性，**绝不** ``POST /images/create``；
        - ``IfNotPresent``：本地缺失才 pull；
        - ``Always``：强制 pull（跨主机/仓库场景）。

        pull 后**再次校验本地存在性**，避免把「接口 200 但镜像没落地」当成成功。
        """
        effective = policy or self.policy
        ref = ensure_image_allowed(image, effective)
        mode = normalize_pull_policy(effective.pull_policy)
        present = await self.image_present(ref)
        if mode == PULL_POLICY_NEVER:
            if not present:
                raise ProvisionFailed(
                    CODE_IMAGE_NOT_PRESENT,
                    f"本地无镜像 {ref} 且 image_pull_policy=Never（D14 镜像预构建模型："
                    "请在 node 主机构建/载入该镜像，或显式设置 IfNotPresent/Always）",
                )
            return {"image": ref, "policy": mode, "pulled": False, "present": True}
        if mode == PULL_POLICY_IF_NOT_PRESENT and present:
            return {"image": ref, "policy": mode, "pulled": False, "present": True}

        name, tag = split_image_ref(ref)
        params: dict[str, str] = {"fromImage": name}
        if tag:
            params["tag"] = tag
        response = await self._http().post(
            f"{self.base_url}/images/create", params=params, timeout=self.pull_timeout_seconds
        )
        if response.status_code >= 400:
            raise ProvisionFailed(
                CODE_IMAGE_PULL_FAILED,
                f"pull 失败: {response.status_code} {self._short_body(response)}",
            )
        if not await self.image_present(ref):
            raise ProvisionFailed(CODE_IMAGE_PULL_FAILED, f"pull 返回成功但本地仍无镜像 {ref}")
        return {"image": ref, "policy": mode, "pulled": True, "present": True}

    async def create_container(
        self,
        spec: Mapping[str, Any] | ContainerSpec,
        *,
        policy: ProvisionPolicy | None = None,
        required_labels: Mapping[str, str] | None = None,
        verify_image: bool = True,
    ) -> dict[str, Any]:
        """从零创建 Runtime 容器（**不是** recreate 复制旧容器）。

        - ``spec`` 必须是设计 §4.2 的 provision 对象（未知键/特权/危险网络/危险卷全部拒绝；
          见 ``node/container_spec.py``）；
        - ``verify_image=True`` 时只做**本地存在性**校验（D14 默认不 pull；pull 由
          ``pull_image`` 在 image_pulling 阶段单独完成）；
        - create body 只来自规范化后的白名单字段，不接受调用方直接传 HostConfig。
        """
        effective = policy or self.policy
        normalized = (
            spec
            if isinstance(spec, ContainerSpec)
            else normalize_container_spec(spec, effective, required_labels=required_labels)
        )
        # ContainerSpec 直连时仍复核（防御调用方绕过 normalize_container_spec）
        ensure_image_allowed(normalized.image, effective)
        if required_labels is not None:
            validate_labels(normalized.labels, required=required_labels)
        if verify_image and not await self.image_present(normalized.image):
            raise ProvisionFailed(
                CODE_IMAGE_NOT_PRESENT,
                f"本地无镜像 {normalized.image}（image_pull_policy=Never 时不会 pull；"
                "请先在 node 主机构建/载入镜像）",
            )
        body = normalized.as_create_body()
        response = await self._http().post(
            f"{self.base_url}/containers/create",
            params={"name": normalized.container_name},
            json=body,
        )
        if response.status_code >= 400:
            raise ProvisionFailed(
                CODE_CREATE_FAILED,
                f"创建容器失败: {response.status_code} {self._short_body(response)}",
                details={"container": normalized.container_name, "status": response.status_code},
            )
        payload = self._json_payload(response)
        return {
            "container": normalized.container_name,
            "id": str(payload.get("Id") or ""),
            "image": normalized.image,
            "network": normalized.network,
            "volumes": [f"{name}:{target}" for name, target in normalized.volumes],
            "warnings": list(payload.get("Warnings") or []),
        }

    async def remove_container(
        self, container: str, *, force: bool = False, remove_volumes: bool = False
    ) -> dict[str, Any]:
        """删除容器；404 视为**幂等成功**（已清理），409（运行中且未 force）报错。"""
        name = validate_container_name(container)
        response = await self._http().delete(
            f"{self.base_url}{self._container_path(name)}",
            params={
                "force": "true" if force else "false",
                "v": "true" if remove_volumes else "false",
            },
        )
        if response.status_code in (200, 204):
            return {"container": name, "removed": True}
        if response.status_code == 404:
            return {"container": name, "removed": False}
        raise ProvisionFailed(
            CODE_CONTAINER_REMOVE_FAILED,
            f"删除容器失败: {response.status_code} {self._short_body(response)}",
            details={"container": name, "status": response.status_code},
        )

    async def ensure_volume(
        self, name: str, *, policy: ProvisionPolicy | None = None
    ) -> dict[str, Any]:
        """幂等建卷（同名已存在不报错），并复查卷确实存在。"""
        effective = policy or self.policy
        volume = validate_volume_name(name, effective)
        ensure_provisioning_enabled(effective)
        response = await self._http().post(
            f"{self.base_url}/volumes/create",
            json={
                "Name": volume,
                "Labels": {
                    LABEL_PROVISIONED_BY: PROVISIONED_BY_VALUE,
                    "com.flashagent.managed": "true",
                },
            },
        )
        if response.status_code >= 400:
            raise ProvisionFailed(
                CODE_VOLUME_OP_FAILED,
                f"创建卷失败: {response.status_code} {self._short_body(response)}",
                details={"volume": volume},
            )
        check = await self._http().get(f"{self.base_url}/volumes/{quote(volume, safe='')}")
        if check.status_code != 200:
            raise ProvisionFailed(
                CODE_VOLUME_OP_FAILED,
                f"创建卷后复查失败: {check.status_code}",
                details={"volume": volume},
            )
        return {"volume": volume, "created": response.status_code == 201}

    async def remove_volume(
        self, name: str, *, policy: ProvisionPolicy | None = None
    ) -> dict[str, Any]:
        """删除具名卷；404 视为幂等成功；409（被容器占用）报错。"""
        volume = validate_volume_name(name, policy or self.policy)
        response = await self._http().delete(f"{self.base_url}/volumes/{quote(volume, safe='')}")
        if response.status_code in (200, 204):
            return {"volume": volume, "removed": True}
        if response.status_code == 404:
            return {"volume": volume, "removed": False}
        raise ProvisionFailed(
            CODE_VOLUME_OP_FAILED,
            f"删除卷失败: {response.status_code} {self._short_body(response)}",
            details={"volume": volume},
        )

    async def init_owner(
        self,
        image: str,
        volumes: Any,
        *,
        owner: str = DEFAULT_OWNER,
        policy: ProvisionPolicy | None = None,
        container_name: str | None = None,
    ) -> dict[str, Any]:
        """一次性 root chown（设计 §6.1）：创建 → 启动 → wait → 强制删除。

        - 命令**由 Node 生成**（``chown -R <owner> <target>...``），不接受 Console 传命令；
        - 容器无论如何退出都会被强制删除，不留下 init 残留；
        - 镜像仍过白名单（init 容器也来自预构建镜像）。
        """
        effective = policy or self.policy
        body, targets = build_init_owner_body(image, volumes, policy=effective, owner=owner)
        # init 容器名必须独立前缀：调用方不能借它覆盖 Runtime 容器名
        name = validate_container_name(
            container_name or f"fa-init-{uuid.uuid4().hex[:12]}", prefix="fa-init-"
        )
        if not await self.image_present(str(body["Image"])):
            raise ProvisionFailed(
                CODE_IMAGE_NOT_PRESENT,
                f"本地无镜像 {body['Image']}（init_owner 同样要求镜像预构建）",
            )
        create = await self._http().post(
            f"{self.base_url}/containers/create", params={"name": name}, json=body
        )
        if create.status_code >= 400:
            raise ProvisionFailed(
                CODE_VOLUME_INIT_FAILED,
                f"创建 init 容器失败: {create.status_code} {self._short_body(create)}",
                details={"container": name},
            )
        path = self._container_path(name)
        try:
            start = await self._http().post(f"{self.base_url}{path}/start")
            if start.status_code >= 400:
                raise ProvisionFailed(
                    CODE_VOLUME_INIT_FAILED,
                    f"启动 init 容器失败: {start.status_code} {self._short_body(start)}",
                    details={"container": name},
                )
            wait = await self._http().post(
                f"{self.base_url}{path}/wait",
                params={"condition": "not-running"},
                timeout=self.init_timeout_seconds,
            )
            if wait.status_code >= 400:
                raise ProvisionFailed(
                    CODE_VOLUME_INIT_FAILED,
                    f"等待 init 容器失败: {wait.status_code} {self._short_body(wait)}",
                    details={"container": name},
                )
            status_code = int(self._json_payload(wait).get("StatusCode", -1))
            if status_code != 0:
                raise ProvisionFailed(
                    CODE_VOLUME_INIT_FAILED,
                    f"chown 失败（退出码 {status_code}）: {', '.join(targets)}",
                    details={"container": name, "exit_code": status_code},
                )
            return {
                "container": name,
                "exit_code": status_code,
                "owner": owner.strip(),
                "targets": list(targets),
                "volumes": list(body["HostConfig"]["Binds"]),
            }
        finally:
            await self._force_remove_quietly(name)

    async def _force_remove_quietly(self, container: str) -> None:
        """best-effort 清理（不覆盖原始异常）。"""
        try:
            await self._http().delete(
                f"{self.base_url}{self._container_path(container)}",
                params={"force": "true", "v": "false"},
            )
        except Exception:  # pragma: no cover - 清理失败不应掩盖主错误
            return None


class NoopBackend:
    """开发/测试用：记录调用并模拟镜像/数据卷/容器状态。

    v1.2 F1 W2-2 扩展了 D14 能力（image_present/pull_image/create_container/
    remove_container/ensure_volume/remove_volume/init_owner），**白名单校验与真实后端同源**
    （都走 ``node/container_spec.py``）：测试替身不能成为绕过 fail-closed 的后门。
    既有 stop/start/recreate/rollback 行为保持不变（W1.x 单测依赖 ``calls`` 序列）。
    """

    def __init__(self, *, fail_recreate: bool = False, fail_restart: bool = False,
                 current_image: str = "flash-agent-runtime:0.1.0",
                 images: set[str] | None = None,
                 fail_pull: bool = False,
                 fail_create: bool = False,
                 fail_init_owner: bool = False,
                 policy: ProvisionPolicy | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.current_image = current_image
        self.volumes = ["fa_runtime_data:/data"]
        self.fail_recreate = fail_recreate
        self.fail_restart = fail_restart
        # 本地镜像集合（D14：默认只有"当前镜像"，模拟预构建结果）
        self.images: set[str] = set(images) if images is not None else {current_image}
        self.fail_pull = fail_pull
        self.fail_create = fail_create
        self.fail_init_owner = fail_init_owner
        # 默认空镜像前缀 = 拒绝 provisioning（与生产 ``ProvisionPolicy()`` 一致）
        self.policy = policy or ProvisionPolicy()
        self.containers: dict[str, ContainerSpec] = {}
        self.volume_names: set[str] = set()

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

    # --- v1.2 F1 W2-2 ---
    async def image_present(self, image: str) -> bool:
        try:
            ref = validate_image(image)
        except ValueError as exc:
            raise ProvisionRejected(CODE_IMAGE_REJECTED, str(exc)) from exc
        self.calls.append(("image_present", ref, {}))
        return ref in self.images

    async def pull_image(self, image: str, *, policy: ProvisionPolicy | None = None) -> dict[str, Any]:
        effective = policy or self.policy
        ref = ensure_image_allowed(image, effective)
        mode = normalize_pull_policy(effective.pull_policy)
        self.calls.append(("pull_image", ref, {"policy": mode}))
        present = ref in self.images
        if mode == PULL_POLICY_NEVER:
            if not present:
                raise ProvisionFailed(CODE_IMAGE_NOT_PRESENT, f"本地无镜像 {ref} 且 policy=Never")
            return {"image": ref, "policy": mode, "pulled": False, "present": True}
        if mode == PULL_POLICY_IF_NOT_PRESENT and present:
            return {"image": ref, "policy": mode, "pulled": False, "present": True}
        if self.fail_pull:
            raise ProvisionFailed(CODE_IMAGE_PULL_FAILED, "模拟 pull 失败")
        self.images.add(ref)
        return {"image": ref, "policy": mode, "pulled": True, "present": True}

    async def create_container(
        self,
        spec: Mapping[str, Any] | ContainerSpec,
        *,
        policy: ProvisionPolicy | None = None,
        required_labels: Mapping[str, str] | None = None,
        verify_image: bool = True,
    ) -> dict[str, Any]:
        effective = policy or self.policy
        normalized = (
            spec
            if isinstance(spec, ContainerSpec)
            else normalize_container_spec(spec, effective, required_labels=required_labels)
        )
        ensure_image_allowed(normalized.image, effective)
        self.calls.append((
            "create_container",
            normalized.container_name,
            {"image": normalized.image, "body": normalized.as_create_body()},
        ))
        if verify_image and normalized.image not in self.images:
            raise ProvisionFailed(CODE_IMAGE_NOT_PRESENT, f"本地无镜像 {normalized.image}")
        if self.fail_create:
            raise ProvisionFailed(CODE_CREATE_FAILED, "模拟 create 失败")
        self.containers[normalized.container_name] = normalized
        return {
            "container": normalized.container_name,
            "id": f"noop-{normalized.container_name}",
            "image": normalized.image,
            "network": normalized.network,
            "volumes": [f"{name}:{target}" for name, target in normalized.volumes],
            "warnings": [],
        }

    # --- v1.2 F1 W2-3：容量统计（受管容器清单）---
    async def list_managed_containers(self) -> list[dict[str, Any]]:
        self.calls.append(("list_managed_containers", "", {}))
        return [
            {
                "Names": [f"/{name}"],
                "Image": spec.image,
                "Labels": dict(spec.labels),
                "State": "running",
            }
            for name, spec in self.containers.items()
        ]

    async def remove_container(
        self, container: str, *, force: bool = False, remove_volumes: bool = False
    ) -> dict[str, Any]:
        name = validate_container_name(container)
        self.calls.append(("remove_container", name,
                           {"force": force, "remove_volumes": remove_volumes}))
        spec = self.containers.pop(name, None)
        if spec is not None and remove_volumes:
            for volume, _target in spec.volumes:
                self.volume_names.discard(volume)
        return {"container": name, "removed": spec is not None}

    async def ensure_volume(self, name: str, *, policy: ProvisionPolicy | None = None) -> dict[str, Any]:
        effective = policy or self.policy
        volume = validate_volume_name(name, effective)
        ensure_provisioning_enabled(effective)
        self.calls.append(("ensure_volume", volume, {}))
        existed = volume in self.volume_names
        self.volume_names.add(volume)
        return {"volume": volume, "created": not existed}

    async def remove_volume(self, name: str, *, policy: ProvisionPolicy | None = None) -> dict[str, Any]:
        volume = validate_volume_name(name, policy or self.policy)
        self.calls.append(("remove_volume", volume, {}))
        existed = volume in self.volume_names
        self.volume_names.discard(volume)
        return {"volume": volume, "removed": existed}

    async def init_owner(
        self,
        image: str,
        volumes: Any,
        *,
        owner: str = DEFAULT_OWNER,
        policy: ProvisionPolicy | None = None,
        container_name: str | None = None,
    ) -> dict[str, Any]:
        effective = policy or self.policy
        body, targets = build_init_owner_body(image, volumes, policy=effective, owner=owner)
        name = validate_container_name(
            container_name or f"fa-init-{uuid.uuid4().hex[:12]}", prefix="fa-init-"
        )
        self.calls.append(("init_owner", name,
                           {"image": body["Image"], "cmd": list(body["Cmd"]),
                            "targets": list(targets)}))
        if str(body["Image"]) not in self.images:
            raise ProvisionFailed(CODE_IMAGE_NOT_PRESENT, f"本地无镜像 {body['Image']}")
        if self.fail_init_owner:
            raise ProvisionFailed(CODE_VOLUME_INIT_FAILED, "模拟 chown 失败")
        return {"container": name, "exit_code": 0, "owner": owner.strip(),
                "targets": list(targets), "volumes": list(body["HostConfig"]["Binds"])}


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

    # v1.2 F1 W2-2：D14 能力同样 fail-closed
    async def image_present(self, image: str) -> bool:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 image_present")

    async def pull_image(self, image: str, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 pull_image")

    async def create_container(self, spec: Any, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 create_container")

    async def remove_container(self, container: str, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 remove_container")

    async def ensure_volume(self, name: str, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 ensure_volume")

    async def remove_volume(self, name: str, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 remove_volume")

    async def init_owner(self, image: str, volumes: Any, **_: Any) -> dict[str, Any]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 init_owner")

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        raise BackendUnavailable("未配置容器执行后端（FA_NODE_DOCKER_API），拒绝 list_managed_containers")


def resolve_backend() -> Any:
    """按环境构造后端：配置了 Docker API 就用它，否则返回 UnavailableBackend。

    绝不隐式回退到 docker.sock / docker CLI（C-02 约束）。
    TLS 客户端证书三件套（``FA_NODE_DOCKER_TLS_CA/CERT/KEY``）未配置时保持旧行为。
    v1.2：provisioning 白名单从 ``FA_NODE_ALLOWED_IMAGE_PREFIXES`` 等环境变量读取（D14）。
    """
    host = os.environ.get("FA_NODE_DOCKER_API", "")
    if not host:
        return UnavailableBackend()
    return DockerApiBackend(
        host, tls=DockerTlsConfig.from_env(), policy=ProvisionPolicy.from_env()
    )


def build_backend_from_env() -> Any:
    host = os.environ.get("FA_NODE_DOCKER_API", "")
    if not host:
        raise BackendUnavailable(
            "未配置 FA_NODE_DOCKER_API（Docker API over TCP）；Supervisor 拒绝隐式使用 docker.sock"
        )
    return DockerApiBackend(
        host, tls=DockerTlsConfig.from_env(), policy=ProvisionPolicy.from_env()
    )
