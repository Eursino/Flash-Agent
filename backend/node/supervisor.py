"""Node Supervisor（C-01 骨架 / C-02 白名单 / C-03 重启序列的基础实现）。

安全约束：
- **只接受白名单动作**，禁止任意 shell、Compose 文件、镜像名或参数透传；
- 不挂载 docker.sock：容器操作通过注入的执行后端（Docker API over TCP / 本地 agent）完成；
- 重启用有序阶段：`draining → stopping → starting → health_checking → online|failed`，
  每个阶段上报进度，供 Console 的 Operation 事件流使用（OPS-005~007）。

v1.2 F1 W2-4：一 Node 多 Runtime 的**生命周期寻址**
--------------------------------------------------
``SupervisorConfig`` 可选挂一个 ``RuntimeRegistry``（``node/runtime_registry.py``）。
动作入口统一走 ``resolve_target(runtime_id)``（设计 §4.5）：

1. 注册表命中 → 该 Runtime 自己的容器名（健康 URL 优先用登记值，否则按容器名派生
   ``http://<container>:8080/health``）；
2. 未命中且单容器配置非空 → 回落到 ``FA_NODE_RUNTIME_CONTAINER`` /
   ``FA_NODE_RUNTIME_HEALTH_URL``（**旧单容器部署行为完全不变**，设计 §7）；
3. 两者都没有 → ``CommandRejected``（``RUNTIME_NOT_MANAGED``），绝不猜名字。

每个动作只操作解析出来的**那一个**容器：``stop/start/restart/recreate/upgrade/rollback/
deprovision`` 对同一 Node 上的其它 Runtime 零副作用。归属 Label 校验仍在
``node/ownership.py``（按请求的 runtime_id 逐容器校验），注册表只是寻址索引。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from node.backends import BackendUnavailable, validate_image
from node.runtime_registry import RuntimeRegistry
from shared.protocols import provisioning as provisioning_protocol

#: v1.2 F1 W2-3：``provision`` 进白名单（设计 §4.4），但**执行**在
#: ``node/provisioner.py`` —— Supervisor 只做动作放行与参数形状校验，避免两套编排漂移。
#: v1.2 F1 W2-4：追加 ``deprovision``（按 runtime_id 删除本 Node 的 Runtime 容器/可选卷）。
ALLOWED_ACTIONS = frozenset(
    {
        "restart", "start", "stop", "health", "reconcile", "recreate", "upgrade", "rollback",
        "provision", "deprovision",
    }
)

PHASE_BACKUP = "backup_verified"
PHASE_DRAINING = "draining"
PHASE_STOPPING = "stopping"
PHASE_STARTING = "starting"
PHASE_RECREATING = "recreating"
PHASE_ROLLING_BACK = "rolling_back"
PHASE_HEALTH_CHECKING = "health_checking"
PHASE_ONLINE = "online"
PHASE_FAILED = "failed"
PHASE_ROLLED_BACK = "rolled_back"
PHASE_DEPROVISIONING = "deprovisioning"
PHASE_DEPROVISIONED = "deprovisioned"

#: 旧单容器部署的缺省值（设计 §7：行为必须与 v1.1 逐字一致）。
DEFAULT_RUNTIME_CONTAINER = "flash-agent-runtime"
DEFAULT_RUNTIME_HEALTH_URL = "http://runtime:8080/health"
#: 注册表命中的 Runtime 若没有登记健康 URL，则按容器名派生（同网络 DNS）。
DEFAULT_HEALTH_PORT = 8080
DEFAULT_HEALTH_PATH = "/health"

#: 设计 §5.4：生命周期动作找不到容器时必须明确拒绝，而不是操作「看起来像」的那个。
CODE_RUNTIME_NOT_MANAGED = "RUNTIME_NOT_MANAGED"
CODE_DEPROVISION_FAILED = "DEPROVISION_FAILED"
CODE_DEPROVISION_VOLUME_FAILED = "DEPROVISION_VOLUME_REMOVE_FAILED"

#: ``deprovision`` payload（设计 §4.2）：容器名可省略（以 runtime_id 寻址为准），
#: 但不允许出现未授权键。v1.2 F1 W2-7：与 Console 组装端同源。
DEPROVISION_KEYS = provisioning_protocol.DEPROVISION_KEYS



class CommandRejected(ValueError):
    """非白名单动作或不安全参数。"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _failure_info(exc: BaseException, fallback: dict[str, Any] | None) -> dict[str, Any]:
    """重建失败时优先使用后端带回的旧容器/镜像信息，保证回滚有据可依。"""
    info = getattr(exc, "info", None)
    if isinstance(info, dict) and info:
        return dict(info)
    return dict(fallback or {})


class ContainerBackend(Protocol):
    async def stop(self, container: str) -> None: ...

    async def start(self, container: str) -> None: ...

    async def recreate(
        self, container: str, image: str | None = None, *, preserve_volumes: bool = True
    ) -> dict[str, Any]: ...

    async def rollback(self, container: str, **kwargs: Any) -> dict[str, Any]: ...

    # v1.2 F1 W2-4：deprovision 需要的能力（W2-2 已在 DockerApiBackend/NoopBackend 提供）。
    async def remove_container(
        self, container: str, *, force: bool = False, remove_volumes: bool = False
    ) -> dict[str, Any]: ...

    async def remove_volume(self, name: str, *, policy: Any = None) -> dict[str, Any]: ...


class HealthChecker(Protocol):
    async def check(self, url: str, *, timeout_seconds: float) -> bool: ...


class HttpHealthChecker:
    """对 Runtime 的 /health 做一次探测（不依赖 Docker）。"""

    def __init__(self, client: Any = None) -> None:
        self._client = client

    async def check(self, url: str, *, timeout_seconds: float = 5.0) -> bool:
        import httpx

        try:
            if self._client is not None:
                response = await self._client.get(url, timeout=timeout_seconds)
            else:
                async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                    response = await client.get(url)
            return response.status_code == 200
        except Exception:
            return False


@dataclass(frozen=True, slots=True)
class ContainerTarget:
    """一次生命周期动作解析出来的**唯一**容器（寻址结果，不可变）。

    ``source`` 取值：``registry``（本 Node 注册表命中）/ ``fallback``（旧单容器配置回落）/
    ``legacy``（调用方没有给 runtime_id，HTTP 旁路的历史语义）。
    """

    container: str
    health_url: str
    source: str
    runtime_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "container": self.container,
            "source": self.source,
        }


def derive_health_url(container: str) -> str:
    """注册表命中但无登记 URL 时按容器名派生：``http://<container>:8080/health``。"""
    return f"http://{container}:{DEFAULT_HEALTH_PORT}{DEFAULT_HEALTH_PATH}"


@dataclass(slots=True)
class SupervisorConfig:
    node_id: str
    container: str
    health_url: str
    drain_seconds: float = 2.0
    stop_timeout_seconds: float = 15.0
    start_timeout_seconds: float = 20.0
    health_timeout_seconds: float = 30.0
    health_poll_interval: float = 1.0
    #: v1.2 F1 W2-4：一 Node 多 Runtime 的容器注册表（None = 纯单容器模式）。
    registry: "RuntimeRegistry | None" = None
    #: 注册表未命中时是否允许回落到 ``container``（旧单容器部署 = True）。
    #: 显式把 ``FA_NODE_RUNTIME_CONTAINER`` 设为空串即关闭回落（只认注册表）。
    fallback_container_enabled: bool = True

    @classmethod
    def from_env(cls) -> "SupervisorConfig":
        raw_container = os.environ.get("FA_NODE_RUNTIME_CONTAINER")
        raw_health = os.environ.get("FA_NODE_RUNTIME_HEALTH_URL")
        # 未配置 = 保持 v1.1 缺省值（容器名/健康 URL）；配置为空串 = 显式关闭单容器回落。
        container = DEFAULT_RUNTIME_CONTAINER if raw_container is None else raw_container.strip()
        health_url = DEFAULT_RUNTIME_HEALTH_URL if raw_health is None else raw_health.strip()
        return cls(
            node_id=os.environ.get("FA_NODE_ID", ""),
            container=container,
            health_url=health_url,
            fallback_container_enabled=bool(container),
        )



@dataclass(slots=True)
class PhaseReport:
    phase: str
    status: str
    message: str
    at: str


@dataclass(slots=True)
class SupervisorResult:
    action: str
    ok: bool
    phases: list[PhaseReport] = field(default_factory=list)
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "ok": self.ok,
            "error": self.error,
            "details": self.details,
            "phases": [
                {"phase": p.phase, "status": p.status, "message": p.message, "at": p.at}
                for p in self.phases
            ],
        }


class Supervisor:
    def __init__(
        self,
        config: SupervisorConfig,
        backend: ContainerBackend,
        *,
        health_checker: HealthChecker | None = None,
        sleep: Any = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self.health_checker = health_checker or HttpHealthChecker()
        self._sleep = sleep or asyncio.sleep
        self._phases: list[PhaseReport] = []

    # --- 寻址（v1.2 F1 W2-4，设计 §4.5）------------------------------------
    def resolve_target(self, runtime_id: str | None = None) -> ContainerTarget:
        """把 ``runtime_id`` 解析成本 Node 上的**唯一**容器（注册表 → 回落 → 拒绝）。

        没有 ``runtime_id`` 时保持 HTTP 旁路的历史语义（单容器配置），行为与 v1.1 一致。
        """
        runtime = (runtime_id or "").strip()
        if not runtime:
            target = ContainerTarget(
                container=self.config.container,
                health_url=self.config.health_url,
                source="legacy",
            )
        else:
            registry = self.config.registry
            binding = registry.binding_for(runtime) if registry is not None else None
            if binding is not None:
                target = ContainerTarget(
                    runtime_id=runtime,
                    container=binding.container,
                    health_url=binding.health_url or derive_health_url(binding.container),
                    source="registry",
                )
            elif self.config.fallback_container_enabled and self.config.container:
                target = ContainerTarget(
                    runtime_id=runtime,
                    container=self.config.container,
                    health_url=self.config.health_url,
                    source="fallback",
                )
            else:
                raise CommandRejected(
                    f"{CODE_RUNTIME_NOT_MANAGED}: Runtime {runtime} 不在本 Node 容器注册表，"
                    "且未配置 FA_NODE_RUNTIME_CONTAINER 单容器回落；请先 provision 或核对 Node 配置"
                )
        self._check_container_name(target.container)
        return target

    @staticmethod
    def _check_container_name(container: str) -> None:
        """容器名形状校验（与历史一致：非空、不带路径分隔符）。"""
        if not container or "/" in container or "\\" in container:
            raise CommandRejected(f"容器名非法: {container!r}")

    # --- 入口 ---
    async def execute(
        self,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        runtime_id: str | None = None,
        target: ContainerTarget | None = None,
    ) -> SupervisorResult:
        params = params or {}
        if action == "provision":
            self._validate(action, params)
            raise CommandRejected(
                "provision 由 Provisioner 编排（ControlClient / 控制面下发）；"
                "Supervisor 白名单仅用于参数校验，不直接执行"
            )
        resolved = target or self.resolve_target(runtime_id)
        self._validate(action, params, resolved)
        self._phases = []
        try:
            if action == "restart":
                return await self._restart(resolved)
            if action == "start":
                return await self._start_only(resolved)
            if action == "stop":
                return await self._stop_only(resolved)
            if action == "health":
                return await self._health_only(resolved)
            if action == "recreate":
                return await self._recreate(params, resolved)
            if action == "upgrade":
                return await self._upgrade(params, resolved)
            if action == "rollback":
                return await self._rollback(params, resolved)
            if action == "deprovision":
                return await self._deprovision(params, resolved)
            return await self._reconcile(resolved)
        except BackendUnavailable:
            raise
        except Exception as exc:  # 失败也要有阶段记录
            self._record(PHASE_FAILED, "failed", f"{type(exc).__name__}: {exc}")
            return SupervisorResult(action=action, ok=False, phases=list(self._phases),
                                    error=str(exc), details=resolved.as_dict())

    # --- 校验 ---
    def _validate(
        self,
        action: str,
        params: dict[str, Any],
        target: ContainerTarget | None = None,
    ) -> None:
        if action not in ALLOWED_ACTIONS:
            raise CommandRejected(f"动作不在白名单: {action}")
        forbidden_keys = {"command", "cmd", "shell", "compose_file", "image", "args"}
        if forbidden_keys & set(params):
            raise CommandRejected("拒绝透传 shell/Compose/镜像参数")
        # provision 的容器名在 provision 对象里（由 Provisioner 深度校验），不依赖单容器配置。
        if action != "provision":
            self._check_container_name(target.container if target else self.config.container)
        allowed_keys = {
            "target_image", "backup_id", "grace_period_seconds", "reason",
            "require_healthy_after", "skip_backup",
            # v1.2 F1 W2-3：provision 的 provision 对象 + 顶层 runtime_id
            "provision", "runtime_id",
            # v1.2 F1 W2-4：deprovision 的 deprovision 对象（容器名/卷）
            "deprovision",
        }
        unknown = set(params) - allowed_keys
        if unknown:
            raise CommandRejected(f"未授权参数: {sorted(unknown)}")
        if action == "provision":
            if not isinstance(params.get("provision"), Mapping):
                raise CommandRejected(
                    "provision 动作必须提供 provision 对象（深度白名单校验在 node/provisioner.py）"
                )
            if not str(params.get("runtime_id") or "").strip():
                raise CommandRejected("provision 动作必须提供 runtime_id")
        if action == "deprovision":
            payload = params.get("deprovision")
            if payload is not None and not isinstance(payload, Mapping):
                raise CommandRejected("deprovision 必须是对象")
            dep = dict(payload or {})
            unknown_keys = set(dep) - DEPROVISION_KEYS
            if unknown_keys:
                raise CommandRejected(
                    f"deprovision 含未授权键 {sorted(unknown_keys)}（只允许 {sorted(DEPROVISION_KEYS)}）"
                )
            declared = str(dep.get("container_name") or "").strip()
            if target is not None and declared and declared != target.container:
                raise CommandRejected(
                    f"容器名与 runtime_id 寻址不一致（{declared} ≠ {target.container}），"
                    "拒绝执行（防越权）"
                )
            if dep.get("remove_volumes") not in (None, True, False):
                raise CommandRejected("deprovision.remove_volumes 必须是布尔值")
            volume_names = dep.get("volume_names")
            if volume_names is not None and not isinstance(volume_names, (list, tuple)):
                raise CommandRejected("deprovision.volume_names 必须是数组")
            if dep.get("remove_volumes") and not volume_names:
                raise CommandRejected(
                    "remove_volumes=true 必须显式给出 volume_names（删卷需 Console 二次确认）"
                )
        if action == "upgrade":
            if not params.get("target_image"):
                raise CommandRejected("upgrade 必须提供 target_image")
            if not params.get("backup_id") and not params.get("skip_backup"):
                raise CommandRejected("upgrade 必须先完成在线备份（缺少 backup_id）")
        if action == "rollback" and not params.get("target_image"):
            raise CommandRejected("rollback 必须提供 target_image")
        if params.get("target_image"):
            try:
                validate_image(str(params["target_image"]))
            except ValueError as exc:
                raise CommandRejected(str(exc)) from exc

    # --- 动作 ---
    async def _restart(self, target: ContainerTarget) -> SupervisorResult:
        self._record(PHASE_DRAINING, "running", "停止接收新任务，等待在途任务排空")
        await self._sleep(self.config.drain_seconds)

        self._record(PHASE_STOPPING, "running", "停止 Runtime 容器")
        await self._with_timeout(
            self.backend.stop(target.container), self.config.stop_timeout_seconds, "停止超时"
        )

        self._record(PHASE_STARTING, "running", "启动 Runtime 容器")
        await self._with_timeout(
            self.backend.start(target.container), self.config.start_timeout_seconds, "启动超时"
        )

        self._record(PHASE_HEALTH_CHECKING, "running", "等待 Runtime 健康检查通过")
        healthy = await self._wait_healthy(target.health_url)
        if not healthy:
            self._record(PHASE_FAILED, "failed", "健康检查未通过")
            return SupervisorResult(action="restart", ok=False, phases=list(self._phases),
                                    error="health_check_failed", details=target.as_dict())
        self._record(PHASE_ONLINE, "succeeded", "Runtime 重新上线")
        return SupervisorResult(action="restart", ok=True, phases=list(self._phases),
                                details=target.as_dict())

    async def _start_only(self, target: ContainerTarget) -> SupervisorResult:
        self._record(PHASE_STARTING, "running", "启动 Runtime 容器")
        await self._with_timeout(
            self.backend.start(target.container), self.config.start_timeout_seconds, "启动超时"
        )
        self._record(PHASE_HEALTH_CHECKING, "running", "健康检查")
        healthy = await self._wait_healthy(target.health_url)
        if not healthy:
            self._record(PHASE_FAILED, "failed", "健康检查未通过")
            return SupervisorResult("start", False, list(self._phases), "health_check_failed",
                                    details=target.as_dict())
        self._record(PHASE_ONLINE, "succeeded", "Runtime 在线")
        return SupervisorResult("start", True, list(self._phases), details=target.as_dict())

    async def _stop_only(self, target: ContainerTarget) -> SupervisorResult:
        self._record(PHASE_DRAINING, "running", "排空")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_STOPPING, "running", "停止容器")
        await self._with_timeout(
            self.backend.stop(target.container), self.config.stop_timeout_seconds, "停止超时"
        )
        self._record("stopped", "succeeded", "Runtime 已停止")
        return SupervisorResult("stop", True, list(self._phases), details=target.as_dict())

    async def _health_only(self, target: ContainerTarget) -> SupervisorResult:
        self._record(PHASE_HEALTH_CHECKING, "running", "健康检查")
        healthy = await self.health_checker.check(
            target.health_url, timeout_seconds=self.config.health_timeout_seconds
        )
        phase = PHASE_ONLINE if healthy else PHASE_FAILED
        self._record(phase, "succeeded" if healthy else "failed",
                     "健康" if healthy else "不健康")
        return SupervisorResult("health", healthy, list(self._phases),
                                None if healthy else "unhealthy", details=target.as_dict())


    async def _recreate(self, params: dict[str, Any], target: ContainerTarget) -> SupervisorResult:
        """容器重建：保留数据卷；失败回滚到旧容器/镜像。"""
        self._record(PHASE_DRAINING, "running", "停止接收新任务，等待在途任务排空")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_STOPPING, "running", "停止 Runtime 容器")
        try:
            await self._with_timeout(
                self.backend.stop(target.container),
                self.config.stop_timeout_seconds, "停止超时",
            )
        except Exception as exc:  # 停止失败也可能已停，继续尝试重建并依赖回滚
            self._record(PHASE_STOPPING, "failed", f"停止失败: {exc}")
        self._record(PHASE_RECREATING, "running", "按原配置重建容器（保留数据卷）")
        info: dict[str, Any] = {}
        try:
            info = await self._with_timeout_result(
                self.backend.recreate(
                    target.container, params.get("target_image"),
                    preserve_volumes=True,
                ),
                self.config.start_timeout_seconds, "重建超时",
            )
        except Exception as exc:
            return await self._rollback_after_failure(
                action="recreate", info=_failure_info(exc, info),
                reason=f"{type(exc).__name__}: {exc}", target=target,
            )
        self._record(PHASE_HEALTH_CHECKING, "running", "等待 Runtime 健康检查通过")
        if not await self._wait_healthy(target.health_url):
            return await self._rollback_after_failure(
                action="recreate", info=info, reason="health_check_failed", target=target,
            )
        self._record(PHASE_ONLINE, "succeeded", "Runtime 重建后上线")
        return SupervisorResult("recreate", True, list(self._phases),
                                details={**target.as_dict(),
                                         "volumes": info.get("volumes", []),
                                         "image": info.get("target_image")})

    async def _upgrade(self, params: dict[str, Any], target: ContainerTarget) -> SupervisorResult:
        """镜像升级：升级前备份（Console 已产出 backup_id）→ 重建 → 健康；失败回滚镜像。"""
        self._record(
            PHASE_BACKUP, "succeeded",
            f"升级前备份已验证 backup_id={params.get('backup_id')}",
        )
        self._record(PHASE_DRAINING, "running", "排空在途任务")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_STOPPING, "running", "停止旧容器")
        try:
            await self._with_timeout(
                self.backend.stop(target.container),
                self.config.stop_timeout_seconds, "停止超时",
            )
        except Exception as exc:
            self._record(PHASE_STOPPING, "failed", f"停止失败: {exc}")
        self._record(PHASE_RECREATING, "running",
                     f"使用目标镜像重建: {params.get('target_image')}")
        info: dict[str, Any] = {}
        try:
            info = await self._with_timeout_result(
                self.backend.recreate(
                    target.container, str(params.get("target_image")),
                    preserve_volumes=True,
                ),
                self.config.start_timeout_seconds, "重建超时",
            )
        except Exception as exc:
            return await self._rollback_after_failure(
                action="upgrade", info=_failure_info(exc, info),
                reason=f"{type(exc).__name__}: {exc}", target=target,
            )
        self._record(PHASE_HEALTH_CHECKING, "running", "新镜像健康检查")
        if not await self._wait_healthy(target.health_url):
            return await self._rollback_after_failure(
                action="upgrade", info=info, reason="health_check_failed", target=target,
            )
        self._record(PHASE_ONLINE, "succeeded",
                     f"升级完成: {info.get('target_image')}")
        return SupervisorResult("upgrade", True, list(self._phases),
                                details={**target.as_dict(),
                                         "volumes": info.get("volumes", []),
                                         "previous_image": info.get("previous_image"),
                                         "target_image": info.get("target_image")})

    async def _rollback(self, params: dict[str, Any], target: ContainerTarget) -> SupervisorResult:
        """显式回滚到指定镜像（固定 tag/digest），保留数据卷。"""
        image = params.get("target_image")
        if not image:  # 正常由 _validate 拦截，此处为防御性检查
            raise CommandRejected("rollback 必须提供 target_image")
        self._record(PHASE_DRAINING, "running", "排空在途任务")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_ROLLING_BACK, "running", f"回滚镜像到 {image}")
        info = await self.backend.recreate(
            target.container, str(image), preserve_volumes=True
        )
        self._record(PHASE_HEALTH_CHECKING, "running", "回滚后健康检查")
        if not await self._wait_healthy(target.health_url):
            self._record(PHASE_FAILED, "failed", "回滚后健康检查未通过")
            return SupervisorResult(
                "rollback", False, list(self._phases), error="reconcile_required",
                details={**target.as_dict(), "requires_reconcile": True,
                         "volumes": info.get("volumes", [])},
            )
        self._record(PHASE_ONLINE, "succeeded", "回滚完成")
        return SupervisorResult("rollback", True, list(self._phases),
                                details={**target.as_dict(),
                                         "volumes": info.get("volumes", []),
                                         "target_image": image})

    async def _rollback_after_failure(
        self, *, action: str, info: dict[str, Any], reason: str,
        target: ContainerTarget,
    ) -> SupervisorResult:
        """升级/重建失败：回滚镜像/旧容器；仍不健康则 reconcile_required。"""
        self._record(PHASE_ROLLING_BACK, "running", f"失败回滚（{reason}）")
        try:
            await self._with_timeout_result(
                self.backend.rollback(
                    target.container,
                    previous_container=info.get("previous_container"),
                    target_image=info.get("previous_image"),
                ),
                self.config.start_timeout_seconds, "回滚超时",
            )
        except Exception as exc:
            self._record(PHASE_FAILED, "failed", f"回滚失败: {exc}")
            return SupervisorResult(
                action, False, list(self._phases), error="reconcile_required",
                details={**target.as_dict(), "requires_reconcile": True,
                         "rollback_error": str(exc)},
            )
        healthy = await self._wait_healthy(target.health_url)
        if not healthy:
            self._record(PHASE_FAILED, "failed", "回滚后健康检查未通过")
            return SupervisorResult(
                action, False, list(self._phases), error="reconcile_required",
                details={**target.as_dict(), "requires_reconcile": True,
                         "rolled_back": False, "volumes": info.get("volumes", [])},
            )
        self._record(PHASE_ROLLED_BACK, "failed",
                     f"{action} 失败，已回滚镜像且数据卷保留")
        return SupervisorResult(
            action, False, list(self._phases),
            error=f"{action}_failed_rolled_back",
            details={**target.as_dict(), "rolled_back": True, "reason": reason,
                     "volumes": info.get("volumes", []),
                     "previous_image": info.get("previous_image")},
        )

    async def _deprovision(
        self, params: dict[str, Any], target: ContainerTarget
    ) -> SupervisorResult:
        """按 runtime_id 删除本 Node 的 Runtime 容器（可选删卷），并清掉注册表绑定。

        - ``container_name`` 若下发则必须与注册表寻址结果**逐字一致**（防越权改名）；
        - ``remove_volumes=true`` 必须显式 ``volume_names``（Console 侧二次确认后下发）；
        - 容器 404 = 幂等成功（已清理），仍清掉注册表里的陈旧绑定；
        - 卷删除失败 → 容器已删但结果 failed（``DEPROVISION_VOLUME_REMOVE_FAILED``），
          让人工能看见「卷还在」。
        """
        payload = dict(params.get("deprovision") or {})
        declared = str(payload.get("container_name") or "").strip()
        if declared and declared != target.container:
            raise CommandRejected(
                f"容器名与 runtime_id 寻址不一致（{declared} ≠ {target.container}），拒绝执行（防越权）"
            )
        remove_volumes = bool(payload.get("remove_volumes"))
        volume_names = [str(name) for name in (payload.get("volume_names") or [])]

        self._record(
            PHASE_DEPROVISIONING, "running",
            f"删除 Runtime 容器 {target.container}（runtime_id={target.runtime_id}；"
            f"数据卷{'删除' if remove_volumes else '保留'}）",
        )
        removed = False
        try:
            result = await self._with_timeout_result(
                self.backend.remove_container(target.container, force=True, remove_volumes=False),
                self.config.stop_timeout_seconds, "删除容器超时",
            )
            removed = bool(result.get("removed", True))
        except BackendUnavailable:
            raise
        except Exception as exc:
            self._record(PHASE_FAILED, "failed", f"删除容器失败: {type(exc).__name__}: {exc}")
            return SupervisorResult(
                "deprovision", False, list(self._phases),
                error=f"{CODE_DEPROVISION_FAILED}: {exc}", details=target.as_dict(),
            )

        volume_errors: list[str] = []
        removed_volumes: list[str] = []
        if remove_volumes:
            policy = getattr(self.backend, "policy", None)
            for name in volume_names:
                try:
                    await self._with_timeout_result(
                        self.backend.remove_volume(name, policy=policy),
                        self.config.stop_timeout_seconds, f"删除卷超时: {name}",
                    )
                    removed_volumes.append(name)
                except Exception as exc:  # noqa: BLE001 - 逐卷收集，不中断其它卷
                    volume_errors.append(f"{name}: {type(exc).__name__}: {exc}")

        # 容器已不在（或已删）：注册表绑定必须同步清掉，避免陈旧寻址。
        unregistered = False
        registry = self.config.registry
        if registry is not None and target.runtime_id:
            try:
                unregistered = registry.unregister(target.runtime_id)
            except Exception as exc:  # noqa: BLE001 - 写盘失败要如实上报
                self._record(PHASE_FAILED, "failed", f"注册表移除失败: {exc}")
                return SupervisorResult(
                    "deprovision", False, list(self._phases),
                    error=f"{CODE_DEPROVISION_VOLUME_FAILED}: registry: {exc}",
                    details={**target.as_dict(), "container_removed": removed},
                )

        details = {
            **target.as_dict(),
            "container_removed": removed,
            "found": removed,
            "remove_volumes": remove_volumes,
            "removed_volumes": removed_volumes,
            "volume_errors": volume_errors,
            "registry_unregistered": unregistered,
        }
        if volume_errors:
            self._record(PHASE_FAILED, "failed",
                         "容器已删除，但数据卷删除失败: " + "; ".join(volume_errors))
            return SupervisorResult(
                "deprovision", False, list(self._phases),
                error=CODE_DEPROVISION_VOLUME_FAILED, details=details,
            )
        self._record(
            PHASE_DEPROVISIONED, "succeeded",
            "容器已删除（本就不存在时按幂等成功）" if removed else "容器本就不存在（幂等成功）",
        )
        return SupervisorResult("deprovision", True, list(self._phases), details=details)

    def deprovision_container_absent(
        self,
        target: ContainerTarget,
        *,
        reason: str,
        foreign_container: str | None = None,
        foreign_runtime_id: str | None = None,
    ) -> SupervisorResult:
        """deprovision：本 Runtime 在 Node 上**没有可寻址容器**时按幂等成功收敛。

        v1.2 W4-FIX P2-2b（fail-closed 前提下的死锁修复）：

        - **不调用任何后端删除动作** —— 没有属于该 Runtime 的容器可删；
        - 单容器回落命中「别的 Runtime 的容器」时（归属 Label 明确写了另一个
          runtime_id），绝不删除它，只把容器名/归属写进结果，Console 的
          「先软注销再 deprovision」状态机得以收敛（容量因此能通过 UI 释放）；
        - 结果里同时给 ``manual_command``（与自动路径同源的 teardown 命令），
          运维仍可据此人工清理失败残留。

        安全边界不变：**有主容器时的归属校验仍然 fail-closed**（由
        ``ensure_container_owned`` 负责），这里只处理「没有容器可操作」的情形。
        """
        from shared.protocols import enrollment as enrollment_protocol

        runtime_id = target.runtime_id or ""
        self._phases = []
        self._record(PHASE_DEPROVISIONING, "running", reason)
        message = "本 Runtime 无可寻址容器（幂等成功，未删除任何容器）"
        if foreign_container:
            message += (
                f"；回落容器 {foreign_container} 属于 Runtime {foreign_runtime_id or 'unknown'}，"
                "已跳过（未触碰）"
            )
        self._record(PHASE_DEPROVISIONED, "succeeded", message)
        details: dict[str, Any] = {
            **target.as_dict(),
            "container_removed": False,
            "found": False,
            "container_absent": True,
            "reason": reason[:500],
        }
        if foreign_container:
            details["foreign_container"] = foreign_container
            details["foreign_runtime_id"] = foreign_runtime_id or ""
        if runtime_id:
            details["manual_command"] = enrollment_protocol.runtime_teardown_command(
                runtime_id=runtime_id
            )
        return SupervisorResult("deprovision", True, list(self._phases), details=details)

    async def _reconcile(self, target: ContainerTarget) -> SupervisorResult:
        """无法确认上一步结果时，先探测健康再决定是否需要重启。"""
        self._record("reconciling", "running", "探测 Runtime 实际状态")
        healthy = await self.health_checker.check(
            target.health_url, timeout_seconds=self.config.health_timeout_seconds
        )
        if healthy:
            self._record(PHASE_ONLINE, "succeeded", "实际状态在线，无需重启")
            return SupervisorResult("reconcile", True, list(self._phases),
                                    details=target.as_dict())
        self._record("reconcile_required", "failed", "实际状态不确定，需要重启或人工确认")
        return SupervisorResult("reconcile", False, list(self._phases), "reconcile_required",
                                details=target.as_dict())

    # --- 辅助 ---
    async def _wait_healthy(self, health_url: str) -> bool:
        deadline = time.monotonic() + self.config.health_timeout_seconds
        while time.monotonic() < deadline:
            if await self.health_checker.check(
                health_url, timeout_seconds=self.config.health_poll_interval
            ):
                return True
            await self._sleep(self.config.health_poll_interval)
        return False


    @staticmethod
    async def _with_timeout(coro: Any, timeout: float, message: str) -> None:
        try:
            await asyncio.wait_for(coro, timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(message) from exc

    @staticmethod
    async def _with_timeout_result(coro: Any, timeout: float, message: str) -> Any:
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(message) from exc

    def _record(self, phase: str, status: str, message: str) -> None:
        self._phases.append(PhaseReport(phase=phase, status=status, message=message, at=utc_now()))


async def main() -> int:  # pragma: no cover - 进程入口
    """Supervisor 进程入口：仅执行一次白名单动作后退出（由 Node 的调度方驱动）。"""
    import sys

    from node.backends import build_backend_from_env

    action = sys.argv[1] if len(sys.argv) > 1 else "health"
    config = SupervisorConfig.from_env()
    supervisor = Supervisor(config, build_backend_from_env())
    result = await supervisor.execute(action)
    import json

    print(json.dumps(result.as_dict(), ensure_ascii=False))
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(main()))
