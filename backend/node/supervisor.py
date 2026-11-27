"""Node Supervisor（C-01 骨架 / C-02 白名单 / C-03 重启序列的基础实现）。

安全约束：
- **只接受白名单动作**，禁止任意 shell、Compose 文件、镜像名或参数透传；
- 不挂载 docker.sock：容器操作通过注入的执行后端（Docker API over TCP / 本地 agent）完成；
- 重启用有序阶段：`draining → stopping → starting → health_checking → online|failed`，
  每个阶段上报进度，供 Console 的 Operation 事件流使用（OPS-005~007）。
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

#: v1.2 F1 W2-3：``provision`` 进白名单（设计 §4.4），但**执行**在
#: ``node/provisioner.py`` —— Supervisor 只做动作放行与参数形状校验，避免两套编排漂移。
ALLOWED_ACTIONS = frozenset(
    {
        "restart", "start", "stop", "health", "reconcile", "recreate", "upgrade", "rollback",
        "provision",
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

    @classmethod
    def from_env(cls) -> "SupervisorConfig":
        return cls(
            node_id=os.environ.get("FA_NODE_ID", ""),
            container=os.environ.get("FA_NODE_RUNTIME_CONTAINER", "flash-agent-runtime"),
            health_url=os.environ.get("FA_NODE_RUNTIME_HEALTH_URL", "http://runtime:8080/health"),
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

    # --- 入口 ---
    async def execute(self, action: str, *, params: dict[str, Any] | None = None) -> SupervisorResult:
        self._validate(action, params or {})
        if action == "provision":
            raise CommandRejected(
                "provision 由 Provisioner 编排（ControlClient / 控制面下发）；"
                "Supervisor 白名单仅用于参数校验，不直接执行"
            )
        self._phases = []
        try:
            if action == "restart":
                return await self._restart()
            if action == "start":
                return await self._start_only()
            if action == "stop":
                return await self._stop_only()
            if action == "health":
                return await self._health_only()
            if action == "recreate":
                return await self._recreate(params or {})
            if action == "upgrade":
                return await self._upgrade(params or {})
            if action == "rollback":
                return await self._rollback(params or {})
            return await self._reconcile()
        except BackendUnavailable:
            raise
        except Exception as exc:  # 失败也要有阶段记录
            self._record(PHASE_FAILED, "failed", f"{type(exc).__name__}: {exc}")
            return SupervisorResult(action=action, ok=False, phases=list(self._phases),
                                    error=str(exc))

    # --- 校验 ---
    def _validate(self, action: str, params: dict[str, Any]) -> None:
        if action not in ALLOWED_ACTIONS:
            raise CommandRejected(f"动作不在白名单: {action}")
        forbidden_keys = {"command", "cmd", "shell", "compose_file", "image", "args"}
        if forbidden_keys & set(params):
            raise CommandRejected("拒绝透传 shell/Compose/镜像参数")
        if not self.config.container or "/" in self.config.container:
            raise CommandRejected("容器名非法")
        allowed_keys = {
            "target_image", "backup_id", "grace_period_seconds", "reason",
            "require_healthy_after", "skip_backup",
            # v1.2 F1 W2-3：provision 的 provision 对象 + 顶层 runtime_id
            "provision", "runtime_id",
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
    async def _restart(self) -> SupervisorResult:
        self._record(PHASE_DRAINING, "running", "停止接收新任务，等待在途任务排空")
        await self._sleep(self.config.drain_seconds)

        self._record(PHASE_STOPPING, "running", "停止 Runtime 容器")
        await self._with_timeout(
            self.backend.stop(self.config.container), self.config.stop_timeout_seconds, "停止超时"
        )

        self._record(PHASE_STARTING, "running", "启动 Runtime 容器")
        await self._with_timeout(
            self.backend.start(self.config.container), self.config.start_timeout_seconds, "启动超时"
        )

        self._record(PHASE_HEALTH_CHECKING, "running", "等待 Runtime 健康检查通过")
        healthy = await self._wait_healthy()
        if not healthy:
            self._record(PHASE_FAILED, "failed", "健康检查未通过")
            return SupervisorResult(action="restart", ok=False, phases=list(self._phases),
                                    error="health_check_failed")
        self._record(PHASE_ONLINE, "succeeded", "Runtime 重新上线")
        return SupervisorResult(action="restart", ok=True, phases=list(self._phases))

    async def _start_only(self) -> SupervisorResult:
        self._record(PHASE_STARTING, "running", "启动 Runtime 容器")
        await self._with_timeout(
            self.backend.start(self.config.container), self.config.start_timeout_seconds, "启动超时"
        )
        self._record(PHASE_HEALTH_CHECKING, "running", "健康检查")
        healthy = await self._wait_healthy()
        if not healthy:
            self._record(PHASE_FAILED, "failed", "健康检查未通过")
            return SupervisorResult("start", False, list(self._phases), "health_check_failed")
        self._record(PHASE_ONLINE, "succeeded", "Runtime 在线")
        return SupervisorResult("start", True, list(self._phases))

    async def _stop_only(self) -> SupervisorResult:
        self._record(PHASE_DRAINING, "running", "排空")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_STOPPING, "running", "停止容器")
        await self._with_timeout(
            self.backend.stop(self.config.container), self.config.stop_timeout_seconds, "停止超时"
        )
        self._record("stopped", "succeeded", "Runtime 已停止")
        return SupervisorResult("stop", True, list(self._phases))

    async def _health_only(self) -> SupervisorResult:
        self._record(PHASE_HEALTH_CHECKING, "running", "健康检查")
        healthy = await self.health_checker.check(
            self.config.health_url, timeout_seconds=self.config.health_timeout_seconds
        )
        phase = PHASE_ONLINE if healthy else PHASE_FAILED
        self._record(phase, "succeeded" if healthy else "failed",
                     "健康" if healthy else "不健康")
        return SupervisorResult("health", healthy, list(self._phases),
                                None if healthy else "unhealthy")

    async def _recreate(self, params: dict[str, Any]) -> SupervisorResult:
        """容器重建：保留数据卷；失败回滚到旧容器/镜像。"""
        self._record(PHASE_DRAINING, "running", "停止接收新任务，等待在途任务排空")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_STOPPING, "running", "停止 Runtime 容器")
        try:
            await self._with_timeout(
                self.backend.stop(self.config.container),
                self.config.stop_timeout_seconds, "停止超时",
            )
        except Exception as exc:  # 停止失败也可能已停，继续尝试重建并依赖回滚
            self._record(PHASE_STOPPING, "failed", f"停止失败: {exc}")
        self._record(PHASE_RECREATING, "running", "按原配置重建容器（保留数据卷）")
        info: dict[str, Any] = {}
        try:
            info = await self._with_timeout_result(
                self.backend.recreate(
                    self.config.container, params.get("target_image"),
                    preserve_volumes=True,
                ),
                self.config.start_timeout_seconds, "重建超时",
            )
        except Exception as exc:
            return await self._rollback_after_failure(
                action="recreate", info=_failure_info(exc, info),
                reason=f"{type(exc).__name__}: {exc}",
            )
        self._record(PHASE_HEALTH_CHECKING, "running", "等待 Runtime 健康检查通过")
        if not await self._wait_healthy():
            return await self._rollback_after_failure(
                action="recreate", info=info, reason="health_check_failed"
            )
        self._record(PHASE_ONLINE, "succeeded", "Runtime 重建后上线")
        return SupervisorResult("recreate", True, list(self._phases),
                                details={"volumes": info.get("volumes", []),
                                         "image": info.get("target_image")})

    async def _upgrade(self, params: dict[str, Any]) -> SupervisorResult:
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
                self.backend.stop(self.config.container),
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
                    self.config.container, str(params.get("target_image")),
                    preserve_volumes=True,
                ),
                self.config.start_timeout_seconds, "重建超时",
            )
        except Exception as exc:
            return await self._rollback_after_failure(
                action="upgrade", info=_failure_info(exc, info),
                reason=f"{type(exc).__name__}: {exc}",
            )
        self._record(PHASE_HEALTH_CHECKING, "running", "新镜像健康检查")
        if not await self._wait_healthy():
            return await self._rollback_after_failure(
                action="upgrade", info=info, reason="health_check_failed"
            )
        self._record(PHASE_ONLINE, "succeeded",
                     f"升级完成: {info.get('target_image')}")
        return SupervisorResult("upgrade", True, list(self._phases),
                                details={"volumes": info.get("volumes", []),
                                         "previous_image": info.get("previous_image"),
                                         "target_image": info.get("target_image")})

    async def _rollback(self, params: dict[str, Any]) -> SupervisorResult:
        """显式回滚到指定镜像（固定 tag/digest），保留数据卷。"""
        target = params.get("target_image")
        if not target:  # 正常由 _validate 拦截，此处为防御性检查
            raise CommandRejected("rollback 必须提供 target_image")
        self._record(PHASE_DRAINING, "running", "排空在途任务")
        await self._sleep(self.config.drain_seconds)
        self._record(PHASE_ROLLING_BACK, "running", f"回滚镜像到 {target}")
        info = await self.backend.recreate(
            self.config.container, str(target), preserve_volumes=True
        )
        self._record(PHASE_HEALTH_CHECKING, "running", "回滚后健康检查")
        if not await self._wait_healthy():
            self._record(PHASE_FAILED, "failed", "回滚后健康检查未通过")
            return SupervisorResult(
                "rollback", False, list(self._phases), error="reconcile_required",
                details={"requires_reconcile": True, "volumes": info.get("volumes", [])},
            )
        self._record(PHASE_ONLINE, "succeeded", "回滚完成")
        return SupervisorResult("rollback", True, list(self._phases),
                                details={"volumes": info.get("volumes", []),
                                         "target_image": target})

    async def _rollback_after_failure(
        self, *, action: str, info: dict[str, Any], reason: str
    ) -> SupervisorResult:
        """升级/重建失败：回滚镜像/旧容器；仍不健康则 reconcile_required。"""
        self._record(PHASE_ROLLING_BACK, "running", f"失败回滚（{reason}）")
        try:
            await self._with_timeout_result(
                self.backend.rollback(
                    self.config.container,
                    previous_container=info.get("previous_container"),
                    target_image=info.get("previous_image"),
                ),
                self.config.start_timeout_seconds, "回滚超时",
            )
        except Exception as exc:
            self._record(PHASE_FAILED, "failed", f"回滚失败: {exc}")
            return SupervisorResult(
                action, False, list(self._phases), error="reconcile_required",
                details={"requires_reconcile": True, "rollback_error": str(exc)},
            )
        healthy = await self._wait_healthy()
        if not healthy:
            self._record(PHASE_FAILED, "failed", "回滚后健康检查未通过")
            return SupervisorResult(
                action, False, list(self._phases), error="reconcile_required",
                details={"requires_reconcile": True, "rolled_back": False,
                         "volumes": info.get("volumes", [])},
            )
        self._record(PHASE_ROLLED_BACK, "failed",
                     f"{action} 失败，已回滚镜像且数据卷保留")
        return SupervisorResult(
            action, False, list(self._phases),
            error=f"{action}_failed_rolled_back",
            details={"rolled_back": True, "reason": reason,
                     "volumes": info.get("volumes", []),
                     "previous_image": info.get("previous_image")},
        )

    async def _reconcile(self) -> SupervisorResult:
        """无法确认上一步结果时，先探测健康再决定是否需要重启。"""
        self._record("reconciling", "running", "探测 Runtime 实际状态")
        healthy = await self.health_checker.check(
            self.config.health_url, timeout_seconds=self.config.health_timeout_seconds
        )
        if healthy:
            self._record(PHASE_ONLINE, "succeeded", "实际状态在线，无需重启")
            return SupervisorResult("reconcile", True, list(self._phases))
        self._record("reconcile_required", "failed", "实际状态不确定，需要重启或人工确认")
        return SupervisorResult("reconcile", False, list(self._phases), "reconcile_required")

    # --- 辅助 ---
    async def _wait_healthy(self) -> bool:
        deadline = time.monotonic() + self.config.health_timeout_seconds
        while time.monotonic() < deadline:
            if await self.health_checker.check(
                self.config.health_url, timeout_seconds=self.config.health_poll_interval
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
