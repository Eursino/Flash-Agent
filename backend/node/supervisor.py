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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from node.backends import BackendUnavailable

ALLOWED_ACTIONS = frozenset({"restart", "start", "stop", "health", "reconcile"})

PHASE_DRAINING = "draining"
PHASE_STOPPING = "stopping"
PHASE_STARTING = "starting"
PHASE_HEALTH_CHECKING = "health_checking"
PHASE_ONLINE = "online"
PHASE_FAILED = "failed"


class CommandRejected(ValueError):
    """非白名单动作或不安全参数。"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ContainerBackend(Protocol):
    async def stop(self, container: str) -> None: ...

    async def start(self, container: str) -> None: ...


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

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "ok": self.ok,
            "error": self.error,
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
