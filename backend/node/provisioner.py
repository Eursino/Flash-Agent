"""v1.2 F1 W2-3：Node 侧 provisioning 阶段编排（幂等 / 回滚 / 并发容量）。

设计输入
--------
``docs/design/v1.2/01_node_provisioning.md`` §5.1（阶段集合）、§5.3（幂等与对账）、
§6.1（并发/容量）、§8.2（证伪用例）；``docs/requirements_v1.2.md`` D14（镜像预构建模型）。

职责边界
--------
- ``node/container_spec.py``（W2-2）只做**纯校验 + create body 组装**；
- ``node/backends.py``（W2-2）做 Docker HTTP 调用；
- **本模块**把两者编排成一条可重放、可回滚的阶段流水线，并把每个阶段上报给
  Console（``OPERATION_PROGRESS`` 由 ``node/control_client.py`` 负责发送）。

阶段（与设计 §5.1 对齐，缺省 ``image_pull_policy=Never`` 时不发 ``image_pulling``）：

    accepted → image_present [→ image_pulling] → volume_preparing → volume_initializing
      → container_creating → container_starting → health_checking → online

    failed / reconcile_required 是终态。

关键口径
--------
1. **幂等对账先行**：进入任何写操作前先 ``inspect`` 目标容器（设计 §5.3）：
   不存在 → 正常创建；存在且归属/镜像一致且 running → 直接 ``succeeded``（重放）；
   归属不符 → ``PROVISION_LABEL_CONFLICT``；镜像不符 → ``PROVISION_IMAGE_CONFLICT``
   （**不擅自替换**，提示走 recreate/upgrade）；存在但未运行 → 只 ``start + health``。
2. **失败回滚**：``container_creating`` 之后的任一阶段失败 → ``remove_container(force=True,
   remove_volumes=False)``：**不留残留容器、卷保留**；``volume_preparing`` 阶段失败 →
   只删本次新建的卷（设计 §5.1）。回滚本身失败或结果不可判定 →
   ``reconcile_required`` + ``manual_commands``（明确人工出口，绝不谎报成功）。
3. **并发/容量**：单 Node 同时只允许 1 个 provisioning（``asyncio.Lock``，超时 →
   ``PROVISION_IN_PROGRESS``）；受管 Runtime 数 ≤ ``FA_NODE_MAX_RUNTIMES``（默认 3，
   统计走后端 ``list_managed_containers`` 或注入的 ``capacity_source``），超限 →
   ``PROVISION_CAPACITY_EXCEEDED``（创建前拒绝，零副作用）。
4. **凭据**：本模块从不读取/记录 env 值；阶段消息只含 runtime_id/容器名/镜像/挂载点，
   ``FA_ENROLLMENT_TOKEN`` 只在 Console → Node → 容器 env 的链路上流转（设计 §4.1 口径 2）。
5. **上线语义**：``online`` = 容器已启动且健康；``Runtime.status=online`` 仍由 Runtime
   自己带 ``FA_ENROLLMENT_TOKEN`` 注册 + 心跳决定（结果里 ``awaiting_registration=True``）。
"""

from __future__ import annotations

import asyncio
import inspect as py_inspect
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from node.backends import BackendUnavailable
from shared.protocols import provisioning as provisioning_protocol
from node.container_spec import (
    CODE_PARAMS_INVALID,
    DEFAULT_OWNER,
    ContainerSpec,
    ProvisionFailed,
    ProvisionPolicy,
    ProvisionRejected,
    normalize_container_spec,
)
from node.ownership import (
    LABEL_MANAGED,
    LABEL_NODE_ID,
    LABEL_RUNTIME_ID,
    container_labels,
    expected_labels,
)

logger = logging.getLogger("flashagent.node.provisioner")

# --- 阶段（设计 §5.1）-------------------------------------------------------
PHASE_ACCEPTED = "accepted"
PHASE_IMAGE_PRESENT = "image_present"
PHASE_IMAGE_PULLING = "image_pulling"
PHASE_VOLUME_PREPARING = "volume_preparing"
PHASE_VOLUME_INITIALIZING = "volume_initializing"
PHASE_CONTAINER_CREATING = "container_creating"
PHASE_CONTAINER_STARTING = "container_starting"
PHASE_HEALTH_CHECKING = "health_checking"
PHASE_ONLINE = "online"
PHASE_FAILED = "failed"
PHASE_RECONCILE_REQUIRED = "reconcile_required"

#: 成功路径的固定阶段序列（Console/用例据此断言「阶段事件齐全」）。
PHASE_ORDER = (
    PHASE_ACCEPTED,
    PHASE_IMAGE_PRESENT,
    PHASE_VOLUME_PREPARING,
    PHASE_VOLUME_INITIALIZING,
    PHASE_CONTAINER_CREATING,
    PHASE_CONTAINER_STARTING,
    PHASE_HEALTH_CHECKING,
    PHASE_ONLINE,
)

#: 计入容量的容器状态（Docker ``GET /containers/json?all=1`` 的 ``State``）。
#: v1.2 W4-FIX P2-2a：``exited``/``dead``/``created`` 是备份（``-bak16``）或失败残留，
#: 不是 active Runtime；把它们计进 ``FA_NODE_MAX_RUNTIMES`` 会让 Node 在重启/redeploy
#: 后永远「容量已满」，而 Console 侧又已软注销这些 Runtime —— 形成 provision 死锁。
ACTIVE_CONTAINER_STATES = frozenset({"running", "restarting", "paused"})


def container_counts_toward_capacity(item: Mapping[str, Any]) -> bool:
    """该容器是否计入 ``FA_NODE_MAX_RUNTIMES``（v1.2 W4-FIX P2-2a）。

    只认**活跃**容器：``exited``/``dead``/``created`` 是 redeploy 备份（``-bak16``）或
    失败残留，不是 active Runtime。状态字段缺失/无法判定时**计入**（fail-closed：
    宁可提前拒绝一次 provisioning，也不超卖容量）。
    """
    state = item.get("State")
    if isinstance(state, Mapping):  # inspect 形状：{"State": {"Running": bool}}
        running = state.get("Running")
        return True if running is None else bool(running)
    raw = str(state or "").strip().lower()
    if raw:
        return raw in ACTIVE_CONTAINER_STATES
    status = str(item.get("Status") or "").strip().lower()
    if status:
        return status.startswith("up")
    return True

# --- 错误码（设计 §5.4 + 本卡新增，见模块 docstring）-------------------------
CODE_CAPACITY_EXCEEDED = "PROVISION_CAPACITY_EXCEEDED"
CODE_CAPACITY_CHECK_FAILED = "PROVISION_CAPACITY_CHECK_FAILED"
#: 本 Node 已有 provisioning 在执行（设计 §6.1「单 Node 同时最多 1 个」）。
CODE_IN_PROGRESS = "PROVISION_IN_PROGRESS"
CODE_LABEL_CONFLICT = "PROVISION_LABEL_CONFLICT"
CODE_IMAGE_CONFLICT = "PROVISION_IMAGE_CONFLICT"
CODE_START_FAILED = "PROVISION_START_FAILED"
CODE_HEALTH_TIMEOUT = "PROVISION_HEALTH_TIMEOUT"
#: 结果不可判定（Docker 断连/超时/未知异常）→ ``reconcile_required``。
CODE_UNKNOWN = "PROVISION_UNKNOWN"
#: 终态标记：Console 侧据 ``error == "reconcile_required"`` 走人工对账口径。
ERROR_RECONCILE_REQUIRED = "reconcile_required"

# --- provision 对象文法（设计 §4.2；health/init 是段级键，不进 ContainerSpec）--
#: v1.2 F1 W2-7：与 Console 组装端同源（``shared/protocols/provisioning.py``）。
PROVISION_KEYS = provisioning_protocol.PROVISION_KEYS
HEALTH_KEYS = provisioning_protocol.HEALTH_KEYS
INIT_KEYS = provisioning_protocol.INIT_KEYS

DEFAULT_HEALTH_PORT = 8080
DEFAULT_HEALTH_PATH = "/health"
DEFAULT_HEALTH_TIMEOUT_SECONDS = 120.0
MAX_HEALTH_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_RUNTIMES = 3

RUNTIME_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
OWNER_PATTERN = re.compile(r"^\d{1,10}:\d{1,10}$")

MAX_RUNTIMES_ENV = "FA_NODE_MAX_RUNTIMES"
HEALTH_POLL_ENV = "FA_NODE_PROVISION_HEALTH_POLL_SECONDS"
LOCK_WAIT_ENV = "FA_NODE_PROVISION_LOCK_WAIT_SECONDS"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ProvisionUncertain(RuntimeError):
    """阶段结果不可判定（超时/断连/未知异常）：走 ``reconcile_required`` 人工出口。"""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details or {})


@dataclass(slots=True)
class ProvisionPhase:
    """一条阶段进度（字段与 ``supervisor.PhaseReport`` 一致，控制面可直接转发）。"""

    phase: str
    status: str
    message: str
    at: str


@dataclass(slots=True)
class ProvisionResult:
    ok: bool
    runtime_id: str
    container: str
    phases: list[ProvisionPhase] = field(default_factory=list)
    #: 错误码；``reconcile_required`` 表示结果不可判定（Console 走人工对账）。
    error: str | None = None
    error_code: str | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "runtime_id": self.runtime_id,
            "container": self.container,
            "error": self.error,
            "error_code": self.error_code,
            "message": self.message,
            "details": self.details,
            "phases": [
                {"phase": p.phase, "status": p.status, "message": p.message, "at": p.at}
                for p in self.phases
            ],
        }


@dataclass(frozen=True, slots=True)
class ProvisionRequest:
    """校验后的 provisioning 请求（``spec`` 已过 W2-2 白名单）。"""

    runtime_id: str
    spec: ContainerSpec
    health_url: str
    health_timeout_seconds: float
    init_owner: str = DEFAULT_OWNER

    @property
    def volumes_payload(self) -> list[dict[str, str]]:
        return [{"name": name, "target": target} for name, target in self.spec.volumes]


@dataclass(slots=True)
class ProvisionerConfig:
    """编排参数（``from_env`` 是生产入口；默认值与设计 §6.1 一致）。"""

    max_runtimes: int = DEFAULT_MAX_RUNTIMES
    health_poll_interval: float = 1.0
    image_timeout_seconds: float = 300.0
    create_timeout_seconds: float = 60.0
    init_timeout_seconds: float = 120.0
    start_timeout_seconds: float = 30.0
    lock_wait_seconds: float = 30.0

    def __post_init__(self) -> None:
        if isinstance(self.max_runtimes, bool) or not isinstance(self.max_runtimes, int):
            raise ValueError("max_runtimes 必须是整数")
        if self.max_runtimes < 0:
            raise ValueError("max_runtimes 不能为负")
        if self.health_poll_interval <= 0:
            raise ValueError("health_poll_interval 必须为正")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ProvisionerConfig":
        source = os.environ if env is None else env

        def _float(name: str, default: float) -> float:
            raw = (source.get(name) or "").strip()
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError as exc:
                raise ValueError(f"{name} 非法: {raw!r}") from exc
            return value if value > 0 else default

        raw_max = (source.get(MAX_RUNTIMES_ENV) or "").strip()
        max_runtimes = DEFAULT_MAX_RUNTIMES
        if raw_max:
            try:
                max_runtimes = int(raw_max)
            except ValueError as exc:
                raise ValueError(f"{MAX_RUNTIMES_ENV} 非法: {raw_max!r}") from exc
        return cls(
            max_runtimes=max_runtimes,
            health_poll_interval=_float(HEALTH_POLL_ENV, 1.0),
            lock_wait_seconds=_float(LOCK_WAIT_ENV, 30.0),
        )


# --- 校验（纯函数，无 I/O；控制面 precheck 也复用）---------------------------


def _normalize_health(raw: Any, container_name: str) -> tuple[str, float]:
    if raw is None:
        return f"http://{container_name}:{DEFAULT_HEALTH_PORT}{DEFAULT_HEALTH_PATH}", (
            DEFAULT_HEALTH_TIMEOUT_SECONDS
        )
    if not isinstance(raw, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "health 必须是对象")
    unknown = sorted(str(key) for key in set(raw) - HEALTH_KEYS)
    if unknown:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"health 含未授权键 {unknown}（只允许 {sorted(HEALTH_KEYS)}）"
        )
    url = str(raw.get("url") or "").strip()
    if not url:
        url = f"http://{container_name}:{DEFAULT_HEALTH_PORT}{DEFAULT_HEALTH_PATH}"
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ProvisionRejected(CODE_PARAMS_INVALID, f"health.url 非法: {url!r}（只允许 http(s)://host[:port]/path）")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "health.url 含控制字符")
    raw_timeout = raw.get("timeout_seconds", DEFAULT_HEALTH_TIMEOUT_SECONDS)
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "health.timeout_seconds 必须是数字")
    timeout = float(raw_timeout)
    if not 1 <= timeout <= MAX_HEALTH_TIMEOUT_SECONDS:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"health.timeout_seconds 超出范围 1..{int(MAX_HEALTH_TIMEOUT_SECONDS)}"
        )
    return url, timeout


def _normalize_init(raw: Any) -> str:
    if raw is None:
        return DEFAULT_OWNER
    if not isinstance(raw, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "init 必须是对象")
    unknown = sorted(str(key) for key in set(raw) - INIT_KEYS)
    if unknown:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID, f"init 含未授权键 {unknown}（只允许 {sorted(INIT_KEYS)}）"
        )
    owner = str(raw.get("chown") or "").strip() or DEFAULT_OWNER
    if not OWNER_PATTERN.match(owner):
        raise ProvisionRejected(CODE_PARAMS_INVALID, f"init.chown 非法: {owner!r}（只允许 uid:gid）")
    return owner


def normalize_provision_request(
    provision: Any,
    *,
    policy: ProvisionPolicy,
    node_id: str,
    runtime_id: str,
) -> ProvisionRequest:
    """把 Console 的 ``provision`` 对象 + 顶层 ``runtime_id`` 收敛成编排请求。

    未知键一律拒绝（设计 §4.2）；Label 必须与 ``expected_labels(node_id, runtime_id)``
    **完全一致**（W2-2 的 ``validate_provision_labels`` 同源，经 ``normalize_container_spec``
    的 ``required_labels`` 生效）。
    """
    runtime = (runtime_id or "").strip()
    if not RUNTIME_ID_PATTERN.match(runtime):
        raise ProvisionRejected(CODE_PARAMS_INVALID, f"runtime_id 非法: {runtime_id!r}")
    if not isinstance(provision, Mapping):
        raise ProvisionRejected(CODE_PARAMS_INVALID, "provision 必须是对象")
    unknown = sorted(str(key) for key in set(provision) - PROVISION_KEYS)
    if unknown:
        raise ProvisionRejected(
            CODE_PARAMS_INVALID,
            f"provision 含未授权键 {unknown}（只允许 {sorted(PROVISION_KEYS)}）",
        )
    spec_payload = {key: value for key, value in provision.items() if key not in {"health", "init"}}
    spec = normalize_container_spec(
        spec_payload, policy, required_labels=expected_labels(node_id, runtime)
    )
    health_url, health_timeout = _normalize_health(provision.get("health"), spec.container_name)
    init_owner = _normalize_init(provision.get("init"))
    return ProvisionRequest(
        runtime_id=runtime,
        spec=spec,
        health_url=health_url,
        health_timeout_seconds=health_timeout,
        init_owner=init_owner,
    )


def _container_image(detail: Mapping[str, Any]) -> str:
    config = detail.get("Config") or {}
    return str(config.get("Image") or detail.get("Image") or "")


def _container_running(detail: Mapping[str, Any]) -> bool:
    state = detail.get("State") or {}
    return bool(state.get("Running"))


class Provisioner:
    """Node 侧 provisioning 编排（设计 §4.4 ``node/provisioner.py``）。

    ``backend`` 必须是 ``DockerApiBackend`` 形状（W2-2 能力集 + ``inspect``）；
    ``capacity_source`` 可注入可调用对象（``W2-4`` 的 Runtime 注册表接入点），缺省用
    后端 ``list_managed_containers`` 统计受管容器数。
    """

    def __init__(
        self,
        backend: Any,
        *,
        node_id: str = "",
        config: ProvisionerConfig | None = None,
        policy: ProvisionPolicy | None = None,
        health_checker: Any | None = None,
        capacity_source: Callable[[], Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.backend = backend
        self.node_id = node_id
        self.config = config or ProvisionerConfig.from_env()
        self.policy = policy or getattr(backend, "policy", None) or ProvisionPolicy.from_env()
        if health_checker is None:
            from node.supervisor import HttpHealthChecker

            health_checker = HttpHealthChecker()
        self.health_checker = health_checker
        self.capacity_source = capacity_source
        self._sleep = sleep or asyncio.sleep
        self._lock = asyncio.Lock()

    # --- 入口 -------------------------------------------------------------
    @property
    def busy(self) -> bool:
        """是否有 provisioning 在执行（``/ready`` 与 Concurrency 用例使用）。"""
        return self._lock.locked()

    def validate_provision(
        self, provision: Any, *, runtime_id: str, node_id: str | None = None
    ) -> ProvisionRequest:
        """纯校验（无 I/O、无副作用）；控制面 precheck 用它把非法请求变成 NACK。"""
        return normalize_provision_request(
            provision,
            policy=self.policy,
            node_id=self._node(node_id),
            runtime_id=runtime_id,
        )

    async def provision(
        self, provision: Any, *, runtime_id: str, node_id: str | None = None
    ) -> ProvisionResult:
        """执行一次 provisioning（幂等；失败回滚；并发闸；容量闸）。"""
        phases: list[ProvisionPhase] = []
        result = ProvisionResult(
            ok=False, runtime_id=(runtime_id or "").strip(), container="", phases=phases
        )
        try:
            request = self.validate_provision(provision, runtime_id=runtime_id, node_id=node_id)
        except ProvisionRejected as exc:
            # 非法请求：零副作用，直接失败（控制面通常在 precheck 已 NACK）
            result.container = str((provision or {}).get("container_name") or "") if isinstance(
                provision, Mapping
            ) else ""
            self._emit(phases, PHASE_FAILED, "failed", f"{exc.code}: {exc}")
            return self._fail(result, exc.code, str(exc), stage=PHASE_ACCEPTED)

        result.container = request.spec.container_name
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=self.config.lock_wait_seconds)
        except (asyncio.TimeoutError, TimeoutError):
            self._emit(
                phases,
                PHASE_FAILED,
                "failed",
                f"本 Node 已有 provisioning 在执行（>{self.config.lock_wait_seconds:.0f}s），"
                "请稍后重试（单 Node 同时只允许 1 个 provisioning）",
            )
            return self._fail(result, CODE_IN_PROGRESS, "另一 provisioning 正在执行", stage=PHASE_ACCEPTED)
        try:
            self._emit(
                phases,
                PHASE_ACCEPTED,
                "running",
                f"已受理 provisioning runtime_id={request.runtime_id} "
                f"container={request.spec.container_name} image={request.spec.image}",
            )
            return await self._provision_locked(request, phases, result)
        finally:
            self._lock.release()

    # --- 主流程（已持锁）---------------------------------------------------
    async def _provision_locked(
        self, request: ProvisionRequest, phases: list[ProvisionPhase], result: ProvisionResult
    ) -> ProvisionResult:
        name = request.spec.container_name
        try:
            existing = await self._inspect_optional(name)
        except ProvisionUncertain as exc:
            return await self._reconcile(
                result, phases, exc.code, str(exc), stage=PHASE_ACCEPTED,
                container_created=False, created_volumes=[],
            )

        if existing is not None:
            return await self._handle_existing(request, existing, phases, result)

        # 容量闸：创建前拒绝，零副作用（设计 §6.1）
        try:
            managed, inactive = await self._count_managed(exclude_runtime_id=request.runtime_id)
        except ProvisionUncertain as exc:
            self._emit(phases, PHASE_FAILED, "failed", f"容量统计失败：{exc}")
            return self._fail(
                result, CODE_CAPACITY_CHECK_FAILED, str(exc), stage=PHASE_ACCEPTED
            )
        if inactive:
            # 可观测：备份/残留容器被排除在容量之外（P2-2a），排障时能看出「为什么不满了」。
            logger.info(
                "容量统计排除 %s 个非活跃受管容器（exited/created 备份），runtime_id=%s",
                inactive, request.runtime_id,
            )
        if managed >= self.config.max_runtimes:
            message = (
                f"Node 受管 Runtime 已达上限 {managed}/{self.config.max_runtimes}"
                f"（{MAX_RUNTIMES_ENV}）：请换 Node 或先 deprovision 旧 Runtime"
            )
            self._emit(phases, PHASE_FAILED, "failed", message)
            return self._fail(
                result,
                CODE_CAPACITY_EXCEEDED,
                message,
                stage=PHASE_ACCEPTED,
                extra={
                    "managed_runtimes": managed,
                    "max_runtimes": self.config.max_runtimes,
                    "inactive_excluded": inactive,
                },
            )

        created_volumes: list[str] = []
        container_created = False
        stage = PHASE_IMAGE_PRESENT
        try:
            # 1) 镜像（D14：默认 Never，本地预构建；pull 仅 IfNotPresent/Always）
            self._emit(
                phases,
                PHASE_IMAGE_PRESENT,
                "running",
                f"检查本地镜像 {request.spec.image}（image_pull_policy={self.policy.pull_policy}）",
            )
            image_info = await self._run(
                self.backend.pull_image(request.spec.image, policy=self.policy),
                self.config.image_timeout_seconds,
                "镜像检查/pull 超时",
            )
            if image_info.get("pulled"):
                self._emit(phases, PHASE_IMAGE_PULLING, "succeeded", f"已 pull 镜像 {request.spec.image}")

            # 2) 建卷（幂等）
            stage = PHASE_VOLUME_PREPARING
            if request.spec.volumes:
                self._emit(
                    phases,
                    PHASE_VOLUME_PREPARING,
                    "running",
                    f"确保 {len(request.spec.volumes)} 个具名卷存在（幂等）",
                )
                for volume, _target in request.spec.volumes:
                    created = await self._run(
                        self.backend.ensure_volume(volume, policy=self.policy),
                        self.config.create_timeout_seconds,
                        f"建卷超时: {volume}",
                    )
                    if created.get("created"):
                        created_volumes.append(volume)
            else:
                self._emit(phases, PHASE_VOLUME_PREPARING, "skipped", "无数据卷，跳过建卷")

            # 3) 一次性 root chown
            stage = PHASE_VOLUME_INITIALIZING
            if request.spec.volumes:
                self._emit(
                    phases,
                    PHASE_VOLUME_INITIALIZING,
                    "running",
                    f"一次性 root chown -R {request.init_owner} → "
                    + ", ".join(target for _name, target in request.spec.volumes),
                )
                await self._run(
                    self.backend.init_owner(
                        request.spec.image,
                        request.volumes_payload,
                        owner=request.init_owner,
                        policy=self.policy,
                    ),
                    self.config.init_timeout_seconds,
                    "init chown 超时",
                )
            else:
                self._emit(phases, PHASE_VOLUME_INITIALIZING, "skipped", "无数据卷，跳过 chown")

            # 4) create（固定 spec）
            stage = PHASE_CONTAINER_CREATING
            self._emit(phases, PHASE_CONTAINER_CREATING, "running", f"创建容器 {name}（固定白名单 spec）")
            created = await self._run(
                self.backend.create_container(
                    request.spec,
                    policy=self.policy,
                    required_labels=expected_labels(self._node(), request.runtime_id),
                ),
                self.config.create_timeout_seconds,
                "创建容器超时",
            )
            container_created = True
            logger.info(
                "provision container created runtime_id=%s container=%s image=%s id=%s",
                request.runtime_id,
                name,
                request.spec.image,
                created.get("id") or "-",
            )

            # 5) start
            stage = PHASE_CONTAINER_STARTING
            self._emit(phases, PHASE_CONTAINER_STARTING, "running", "启动 Runtime 容器")
            try:
                await self._run(
                    self.backend.start(name),
                    self.config.start_timeout_seconds,
                    "启动容器超时",
                )
            except httpx.HTTPStatusError as exc:
                raise ProvisionFailed(
                    CODE_START_FAILED,
                    f"启动容器失败: HTTP {exc.response.status_code}",
                ) from exc

            # 6) 健康检查
            stage = PHASE_HEALTH_CHECKING
            self._emit(
                phases,
                PHASE_HEALTH_CHECKING,
                "running",
                f"健康检查 {request.health_url}（≤{request.health_timeout_seconds:.0f}s）",
            )
            if not await self._wait_healthy(
                request.health_url, request.health_timeout_seconds
            ):
                raise ProvisionFailed(
                    CODE_HEALTH_TIMEOUT,
                    f"{request.health_timeout_seconds:.0f}s 内健康检查未通过: {request.health_url}",
                )

            # 7) 上线（容器健康；Runtime 自行注册 + 心跳决定 status=online）
            self._emit(
                phases,
                PHASE_ONLINE,
                "succeeded",
                "容器已启动且健康；等待 Runtime 用 FA_ENROLLMENT_TOKEN 注册上线",
            )
            result.ok = True
            result.error = None
            result.error_code = None
            result.message = "ok"
            result.details = {
                "runtime_id": request.runtime_id,
                "container": name,
                "image": request.spec.image,
                "network": request.spec.network,
                "volumes": [f"{v}:{t}" for v, t in request.spec.volumes],
                "health_url": request.health_url,
                "init_owner": request.init_owner if request.spec.volumes else None,
                "pulled": bool(image_info.get("pulled")),
                "idempotent": False,
                "awaiting_registration": True,
            }
            return result
        except ProvisionFailed as exc:
            return await self._fail_after_stage(
                request, phases, result, exc.code, str(exc), stage=stage,
                container_created=container_created, created_volumes=created_volumes,
            )
        except ProvisionRejected as exc:
            return await self._fail_after_stage(
                request, phases, result, exc.code, str(exc), stage=stage,
                container_created=container_created, created_volumes=created_volumes,
            )
        except (ProvisionUncertain, BackendUnavailable, asyncio.TimeoutError, TimeoutError,
                httpx.RequestError) as exc:
            code = getattr(exc, "code", CODE_UNKNOWN)
            return await self._reconcile(
                result, phases, code, f"{type(exc).__name__}: {exc}", stage=stage,
                container_created=container_created, created_volumes=created_volumes,
            )
        except Exception as exc:  # 未知异常：不得谎报成功
            logger.exception("provision 未知异常 runtime_id=%s", request.runtime_id)
            return await self._reconcile(
                result, phases, CODE_UNKNOWN, f"{type(exc).__name__}: {exc}", stage=stage,
                container_created=container_created, created_volumes=created_volumes,
            )

    # --- 幂等对账（设计 §5.3）---------------------------------------------
    async def _handle_existing(
        self,
        request: ProvisionRequest,
        existing: Mapping[str, Any],
        phases: list[ProvisionPhase],
        result: ProvisionResult,
    ) -> ProvisionResult:
        name = request.spec.container_name
        labels = container_labels(dict(existing))
        expected = expected_labels(self._node(), request.runtime_id)
        mismatched = sorted(key for key, value in expected.items() if labels.get(key) != value)
        if mismatched:
            message = (
                f"同名容器 {name} 归属不符（{', '.join(mismatched)}）；"
                "拒绝覆盖，请人工处理或换 runtime_id（PROVISION_LABEL_CONFLICT）"
            )
            self._emit(phases, PHASE_FAILED, "failed", message)
            return self._fail(
                result,
                CODE_LABEL_CONFLICT,
                message,
                stage=PHASE_ACCEPTED,
                extra={
                    "existing_labels": {
                        key: labels.get(key)
                        for key in (LABEL_MANAGED, LABEL_NODE_ID, LABEL_RUNTIME_ID)
                    },
                    "manual_commands": self._manual_commands(name, include_remove=False),
                },
            )

        image = _container_image(existing)
        if image != request.spec.image:
            message = (
                f"同名容器 {name} 镜像不符（现有 {image} ≠ 期望 {request.spec.image}）；"
                "不擅自替换，请改用 recreate/upgrade（PROVISION_IMAGE_CONFLICT）"
            )
            self._emit(phases, PHASE_FAILED, "failed", message)
            return self._fail(
                result,
                CODE_IMAGE_CONFLICT,
                message,
                stage=PHASE_ACCEPTED,
                extra={"existing_image": image, "desired_image": request.spec.image},
            )

        if _container_running(existing):
            for phase in (
                PHASE_IMAGE_PRESENT,
                PHASE_VOLUME_PREPARING,
                PHASE_VOLUME_INITIALIZING,
                PHASE_CONTAINER_CREATING,
                PHASE_CONTAINER_STARTING,
                PHASE_HEALTH_CHECKING,
            ):
                self._emit(phases, phase, "skipped", f"幂等重放：容器 {name} 已存在且运行中")
            self._emit(
                phases,
                PHASE_ONLINE,
                "succeeded",
                "幂等重放：容器已运行且归属/镜像一致（未重复创建）",
            )
            result.ok = True
            result.message = "ok (idempotent replay)"
            result.details = {
                "runtime_id": request.runtime_id,
                "container": name,
                "image": request.spec.image,
                "network": request.spec.network,
                "volumes": [f"{v}:{t}" for v, t in request.spec.volumes],
                "health_url": request.health_url,
                "idempotent": True,
                "replayed": True,
                "awaiting_registration": True,
            }
            return result

        # 存在但未运行：恢复路径（start + health），不重建（设计 §5.3）
        for phase in (PHASE_IMAGE_PRESENT, PHASE_VOLUME_PREPARING, PHASE_VOLUME_INITIALIZING,
                      PHASE_CONTAINER_CREATING):
            self._emit(phases, phase, "skipped", f"恢复路径：容器 {name} 已存在，无需重复创建")
        self._emit(phases, PHASE_CONTAINER_STARTING, "running", "恢复路径：容器已存在但未运行，执行 start")
        try:
            await self._run(
                self.backend.start(name), self.config.start_timeout_seconds, "启动容器超时"
            )
        except Exception as exc:
            return await self._reconcile(
                result, phases, CODE_START_FAILED, f"恢复路径启动失败: {type(exc).__name__}: {exc}",
                stage=PHASE_CONTAINER_STARTING, container_created=False, created_volumes=[],
            )
        self._emit(
            phases,
            PHASE_HEALTH_CHECKING,
            "running",
            f"健康检查 {request.health_url}（≤{request.health_timeout_seconds:.0f}s）",
        )
        if not await self._wait_healthy(request.health_url, request.health_timeout_seconds):
            return await self._fail_after_stage(
                request, phases, result, CODE_HEALTH_TIMEOUT,
                "恢复路径健康检查未通过", stage=PHASE_HEALTH_CHECKING,
                container_created=False, created_volumes=[],
            )
        self._emit(phases, PHASE_ONLINE, "succeeded", "恢复路径完成：容器已启动且健康")
        result.ok = True
        result.message = "ok (recovered)"
        result.details = {
            "runtime_id": request.runtime_id,
            "container": name,
            "image": request.spec.image,
            "network": request.spec.network,
            "volumes": [f"{v}:{t}" for v, t in request.spec.volumes],
            "health_url": request.health_url,
            "idempotent": False,
            "recovered": True,
            "awaiting_registration": True,
        }
        return result

    # --- 失败回滚 ---------------------------------------------------------
    async def _fail_after_stage(
        self,
        request: ProvisionRequest,
        phases: list[ProvisionPhase],
        result: ProvisionResult,
        code: str,
        message: str,
        *,
        stage: str,
        container_created: bool,
        created_volumes: list[str],
    ) -> ProvisionResult:
        """确定性失败 → 回滚本次副作用（容器删、卷留；建卷阶段失败删本次新建卷）。"""
        removed, rollback_error = await self._rollback(
            request.spec.container_name,
            container_created=container_created,
            created_volumes=created_volumes,
            stage=stage,
        )
        if rollback_error:
            self._emit(phases, PHASE_FAILED, "failed", f"{code}: {message}；回滚失败: {rollback_error}")
            return await self._reconcile(
                result, phases, code, message, stage=stage,
                container_created=container_created, created_volumes=created_volumes,
                already_rolled_back=True,
            )
        self._emit(
            phases,
            PHASE_FAILED,
            "failed",
            f"{code}: {message}"
            + ("；已删除本次创建的容器（数据卷保留）" if removed else ""),
        )
        volumes_retained = stage != PHASE_VOLUME_PREPARING
        extra = {
            "stage": stage,
            "rolled_back": True,
            "container_removed": removed,
            "volumes": [f"{v}:{t}" for v, t in request.spec.volumes],
            "volumes_retained": volumes_retained,
            "manual_commands": self._manual_commands(
                request.spec.container_name, include_remove=not removed
            ),
        }
        return self._fail(result, code, message, stage=stage, extra=extra)

    async def _reconcile(
        self,
        result: ProvisionResult,
        phases: list[ProvisionPhase],
        code: str,
        message: str,
        *,
        stage: str,
        container_created: bool,
        created_volumes: list[str],
        already_rolled_back: bool = False,
    ) -> ProvisionResult:
        """结果不可判定 → 先尝试对账（inspect + 健康），仍不确定则人工出口。"""
        name = result.container
        if container_created and not already_rolled_back:
            # 已知本次建了容器：尝试删掉（卷保留），把「不确定」收敛成「确定失败」
            removed, rollback_error = await self._rollback(
                name, container_created=True, created_volumes=created_volumes, stage=stage
            )
            if not rollback_error:
                self._emit(
                    phases,
                    PHASE_FAILED,
                    "failed",
                    f"{code}: {message}；结果不确定但已确认本次容器已清理（数据卷保留）",
                )
                return self._fail(
                    result,
                    code,
                    message,
                    stage=stage,
                    extra={
                        "stage": stage,
                        "rolled_back": True,
                        "container_removed": removed,
                        "volumes_retained": True,
                        "manual_commands": self._manual_commands(name, include_remove=True),
                    },
                )
            message = f"{message}；清理失败: {rollback_error}"

        # 未创建容器时尝试 inspect 判定实际状态（可能上次中断留下了容器）
        if not container_created:
            known_absent = False
            try:
                existing = await self._inspect_optional(name)
            except ProvisionUncertain as exc:
                # 对账本身失败 → 结果仍不可判定 → 直接走人工出口
                message = f"{message}；对账失败: {exc}"
                existing = None
            else:
                if existing is None:
                    known_absent = True
                elif _container_running(existing):
                    healthy = await self.health_checker.check(
                        f"http://{name}:{DEFAULT_HEALTH_PORT}{DEFAULT_HEALTH_PATH}",
                        timeout_seconds=5.0,
                    )
                    if healthy:
                        self._emit(
                            phases,
                            PHASE_ONLINE,
                            "succeeded",
                            "对账：容器实际在运行且健康，按成功收敛（幂等）",
                        )
                        result.ok = True
                        result.message = "ok (reconciled)"
                        result.details = {
                            "runtime_id": result.runtime_id,
                            "container": name,
                            "reconciled": True,
                            "awaiting_registration": True,
                        }
                        return result
            if known_absent:
                self._emit(
                    phases,
                    PHASE_FAILED,
                    "failed",
                    f"{code}: {message}；对账确认无残留容器",
                )
                return self._fail(
                    result, code, message, stage=stage,
                    extra={"stage": stage, "rolled_back": True, "container_removed": False,
                           "volumes_retained": True},
                )

        self._emit(
            phases,
            PHASE_RECONCILE_REQUIRED,
            "reconcile_required",
            f"{code}: {message}；需人工对账（容器名 {name}）",
        )
        result.ok = False
        result.error = ERROR_RECONCILE_REQUIRED
        result.error_code = code
        result.message = message
        result.details = {
            "runtime_id": result.runtime_id,
            "container": name,
            "stage": stage,
            "error_code": code,
            "requires_reconcile": True,
            "manual_commands": self._manual_commands(name, include_remove=True),
        }
        return result

    async def _rollback(
        self,
        name: str,
        *,
        container_created: bool,
        created_volumes: list[str],
        stage: str,
    ) -> tuple[bool, str | None]:
        """回滚本次副作用；返回 ``(容器是否已删除, 错误描述)``。"""
        removed = False
        error: str | None = None
        if container_created:
            try:
                await self.backend.remove_container(name, force=True, remove_volumes=False)
                removed = True
            except Exception as exc:  # noqa: BLE001 - 回滚失败要原样上报，不能吞
                error = f"{type(exc).__name__}: {exc}"
        if stage == PHASE_VOLUME_PREPARING:
            for volume in created_volumes:
                try:
                    await self.backend.remove_volume(volume, policy=self.policy)
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
        return removed, error

    # --- 辅助 -------------------------------------------------------------
    def _node(self, node_id: str | None = None) -> str:
        return node_id or self.node_id or ""

    def _emit(
        self, phases: list[ProvisionPhase], phase: str, status: str, message: str
    ) -> ProvisionPhase:
        event = ProvisionPhase(phase=phase, status=status, message=message, at=utc_now())
        phases.append(event)
        logger.info("provision phase=%s status=%s %s", phase, status, message)
        return event

    def _fail(
        self,
        result: ProvisionResult,
        code: str,
        message: str,
        *,
        stage: str,
        extra: Mapping[str, Any] | None = None,
    ) -> ProvisionResult:
        result.ok = False
        result.error = code
        result.error_code = code
        result.message = message
        result.details = {
            "runtime_id": result.runtime_id,
            "container": result.container,
            "stage": stage,
            "error_code": code,
        }
        if extra:
            result.details.update(dict(extra))
        return result

    @staticmethod
    def _manual_commands(name: str, *, include_remove: bool) -> list[str]:
        """人工出口（设计 §5.1 ``reconcile_required`` / §4.7 回退命令）。

        只给诊断与重试入口；不含任何 token（凭据只在容器 env / Console 侧）。
        """
        commands = [
            f"docker inspect {name}",
            f"docker ps -a --filter name={name}",
            "在 Console 重新发起 provision（本编排幂等，可安全重放）",
            "或改用 POST /api/v1/runtimes/{id}/enrollment 返回的人工 docker run 命令（设计 §4.7 回退）",
        ]
        if include_remove:
            commands.append(
                f"docker rm -f {name}   # 仅在确认该容器是本次失败残留、且数据卷需保留时"
            )
        return commands

    async def _inspect_optional(self, name: str) -> dict[str, Any] | None:
        """inspect 目标容器；404 → ``None``（不存在），其它故障 → ``ProvisionUncertain``。"""
        inspect = getattr(self.backend, "inspect", None)
        if inspect is None:
            raise ProvisionUncertain(
                CODE_UNKNOWN,
                "容器后端不支持 inspect，无法做 provisioning 幂等对账（fail-closed 拒绝创建）",
            )
        try:
            return await inspect(name)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise ProvisionUncertain(
                CODE_UNKNOWN, f"inspect 失败（HTTP {exc.response.status_code}），无法对账"
            ) from exc
        except (httpx.RequestError, BackendUnavailable) as exc:
            raise ProvisionUncertain(
                CODE_UNKNOWN, f"容器后端不可达（{type(exc).__name__}），无法对账"
            ) from exc

    async def _count_managed(self, *, exclude_runtime_id: str) -> tuple[int, int]:
        """统计本 Node **活跃**受管 Runtime 容器数（容量闸，v1.2 W4-FIX P2-2a）。

        返回 ``(active, inactive_excluded)``：

        - ``capacity_source``（W2-4 的多 Runtime 注册表）本身就是「活跃 Runtime」口径，
          备份容器/历史残留根本不会进注册表，因此直接采用它的计数；
        - 兜底路径（Docker Label 过滤）必须自己剔除 **Exited 备份容器**（``-bak16``）
          与失败残留：它们带着旧 Label 但没有在跑，计进容量就是 P2-2 的死锁来源。
          状态无法判定时**计入**（fail-closed：宁可提前拒绝 provisioning，也不超卖）。
        """
        if self.capacity_source is not None:
            value = self.capacity_source()
            if py_inspect.isawaitable(value):
                value = await value
            return int(value), 0
        lister = getattr(self.backend, "list_managed_containers", None)
        if lister is None:
            return 0, 0
        try:
            containers = await lister()
        except Exception as exc:  # noqa: BLE001 - 无法统计 = fail-closed
            raise ProvisionUncertain(
                CODE_CAPACITY_CHECK_FAILED, f"受管容器统计失败: {type(exc).__name__}: {exc}"
            ) from exc
        active = 0
        inactive = 0
        for item in containers or []:
            labels = container_labels(dict(item))
            if labels.get(LABEL_MANAGED) != "true":
                continue
            if str(labels.get(LABEL_RUNTIME_ID) or "") == exclude_runtime_id:
                continue
            if container_counts_toward_capacity(item):
                active += 1
            else:
                inactive += 1
        return active, inactive

    async def _wait_healthy(self, url: str, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if await self.health_checker.check(url, timeout_seconds=self.config.health_poll_interval):
                return True
            await self._sleep(self.config.health_poll_interval)
        return False

    @staticmethod
    async def _run(coro: Any, timeout: float, message: str) -> Any:
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ProvisionUncertain(CODE_UNKNOWN, message) from exc


def provision_phase_order() -> tuple[str, ...]:
    """成功路径阶段序列（``/ready`` 与用例断言用）。"""
    return PHASE_ORDER


__all__ = [
    "PHASE_ACCEPTED",
    "PHASE_IMAGE_PRESENT",
    "PHASE_IMAGE_PULLING",
    "PHASE_VOLUME_PREPARING",
    "PHASE_VOLUME_INITIALIZING",
    "PHASE_CONTAINER_CREATING",
    "PHASE_CONTAINER_STARTING",
    "PHASE_HEALTH_CHECKING",
    "PHASE_ONLINE",
    "PHASE_FAILED",
    "PHASE_RECONCILE_REQUIRED",
    "PHASE_ORDER",
    "ACTIVE_CONTAINER_STATES",
    "CODE_CAPACITY_EXCEEDED",
    "CODE_CAPACITY_CHECK_FAILED",
    "CODE_IN_PROGRESS",
    "CODE_LABEL_CONFLICT",
    "CODE_IMAGE_CONFLICT",
    "CODE_START_FAILED",
    "CODE_HEALTH_TIMEOUT",
    "CODE_UNKNOWN",
    "ERROR_RECONCILE_REQUIRED",
    "PROVISION_KEYS",
    "ProvisionUncertain",
    "ProvisionPhase",
    "ProvisionResult",
    "ProvisionRequest",
    "ProvisionerConfig",
    "Provisioner",
    "normalize_provision_request",
    "provision_phase_order",
    "utc_now",
]
