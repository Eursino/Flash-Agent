"""Node 管理客户端：接收 Console 的 NODE_OPERATION，执行白名单动作并上报阶段。

安全（C-02/C-03）：
- 只接受 ``restart/start/stop/health/reconcile``；
- 先验证 runtime 归属（显式 allowlist + Docker Label），不通过直接 NACK；
- 拒绝任何 shell / compose / image / args 参数透传（Supervisor 再校验一次）；
- 结果不确定（后端不可用 / 超时）→ NACK ``RECONCILE_REQUIRED``，绝不谎报成功；
- 同一 operation_id 重复下发只回放既有阶段，不重复执行（AT-009）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from node.backends import (
    DOCKER_TLS_STATES,
    BackendUnavailable,
    ProvisionPolicy,
    docker_tls_report,
    node_capabilities,
    resolve_backend,
)
from node.ownership import (
    LABEL_RUNTIME_ID,
    ensure_container_owned,
    inspect_container_labels,
    is_runtime_allowed,
    parse_allowlist,
)
from node.provisioner import (
    PHASE_FAILED as PROVISION_PHASE_FAILED,
    Provisioner,
    ProvisionerConfig,
    ProvisionPhase,
    ProvisionRejected,
)
from node.runtime_registry import DEFAULT_REGISTRY_FILENAME, RuntimeRegistry, RuntimeRegistryError
from node.supervisor import (
    ALLOWED_ACTIONS,
    CODE_RUNTIME_NOT_MANAGED,
    CommandRejected,
    ContainerTarget,
    Supervisor,
    SupervisorConfig,
)
from shared.protocols import provisioning as provisioning_protocol
from shared.protocols.envelope import (
    PROTOCOL_VERSION,
    Envelope,
    EnvelopeError,
    EnvelopeType,
    ErrorCode,
    SequenceWindow,
    build_ack,
    make_envelope,
    rfc3339,
)
from shared.protocols.urls import redact_urls

logger = logging.getLogger("flashagent.node.control")

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover
    from websockets.legacy.client import connect as ws_connect  # type: ignore[no-redef]

CREDENTIAL_HEADER = "X-Device-Credential"
NODE_VERSION = "0.1.0"

#: 上报文本上限（``docker_tls.error`` / ``docker_tls.detail``）。
_TLS_TEXT_MAX = 500

#: v1.2 F1：Node 声明可自动 provisioning（设计 §4.2「能力协商」）。
#: 追加能力字段不升协议版本；旧 Console 忽略未知能力。
#: v1.2 F1 W2-7：清单收敛到 ``shared/protocols/provisioning.py``（注册 / HELLO / 心跳同源）。
#: 合入 N1 后**线上一律用** ``node_capabilities(self.backend)``（动态推导，
#: 无容器后端就不报 ``docker_api`` / ``container_provision``）；本常量只作为
#: 「完整能力集」的协议级参照（能力上限/文档口径），不再直接上线。
NODE_CAPABILITIES = provisioning_protocol.NODE_CAPABILITIES


#: v1.2 F1 W2-4：provision 成功但注册表写盘失败 —— 容器在跑却不可寻址，必须如实报失败。
CODE_REGISTRY_FAILED = "RUNTIME_REGISTRY_FAILED"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _redacted_text(value: Any, limit: int = _TLS_TEXT_MAX) -> str | None:
    """出站诊断文本：URL 先脱敏（``user:pass@`` / 查询串一律不出容器），再截断。"""
    if value is None:
        return None
    text = redact_urls(str(value)).strip()
    return text[:limit] or None


async def docker_tls_summary(backend: Any) -> dict[str, Any] | None:
    """注册 / HELLO / 心跳上报的 ``docker_tls`` 摘要（v1.2 OBS N1）。

    数据源与 node ``/ready`` 完全一致（``docker_tls_report``）。Console 侧据此落库
    并在 ``GET /api/v1/nodes`` 出参里透出 —— 修复前 TLS 后端状态只能在 node 容器内
    的 ``/ready`` 看到，Console 既未采集也未下发（B2 复验 N1）。

    ``error``/``detail`` 会进 Console 的库和 UI：``detail`` 在 ``missing`` 态回显
    ``FA_NODE_DOCKER_API`` 地址，因此出站前统一走 ``redact_urls``（凭据与查询串
    不得离开容器）。``state`` 非法/预检异常时返回 ``None``（本次不上报），
    绝不臆造一个状态。
    """
    try:
        report = await asyncio.to_thread(docker_tls_report, backend)
    except Exception as exc:  # pragma: no cover - docker_tls_report 契约上不抛
        logger.warning("Docker TLS 预检失败，本次不上报 docker_tls: %s", exc)
        return None
    state = str(report.get("state") or "")
    if state not in DOCKER_TLS_STATES:  # pragma: no cover - 枚举内state
        logger.warning("docker_tls_report 返回未知 state=%r，本次不上报", state)
        return None
    return {
        "state": state,
        "enabled": bool(report.get("enabled")),
        "error": _redacted_text(report.get("error")),
        "degraded": bool(report.get("degraded")),
        "detail": _redacted_text(report.get("detail")) or "",
    }


@dataclass(slots=True)
class NodeClientConfig:
    console_url: str = "http://127.0.0.1:8000"
    console_ws_url: str = ""
    enrollment_token: str = ""
    node_name: str = "node-dev-1"
    host_label: str = ""
    state_dir: str = "./var/node"
    heartbeat_interval_seconds: float = 15.0
    reconnect_base_seconds: float = 0.5
    reconnect_max_seconds: float = 30.0
    allowed_runtime_ids: set[str] = field(default_factory=set)
    verify_labels: bool = True
    #: v1.2 F1 W2-4：多 Runtime 容器注册表文件；空串 = 纯内存（测试/单容器部署）。
    registry_path: str = ""

    @classmethod
    def from_env(cls) -> "NodeClientConfig":
        state_dir = os.environ.get("FA_NODE_STATE_DIR", "./var/node")
        return cls(
            console_url=os.environ.get("FA_CONSOLE_URL", "http://127.0.0.1:8000"),
            console_ws_url=os.environ.get("FA_CONSOLE_WS_URL", ""),
            enrollment_token=os.environ.get("FA_NODE_ENROLLMENT_TOKEN", ""),
            node_name=os.environ.get("FA_NODE_NAME") or os.environ.get("FA_NODE_ID", "node-dev-1"),
            host_label=os.environ.get("FA_NODE_HOST_LABEL", ""),
            state_dir=state_dir,
            heartbeat_interval_seconds=float(os.environ.get("FA_HEARTBEAT_INTERVAL_SECONDS", "15")),
            allowed_runtime_ids=parse_allowlist(os.environ.get("FA_NODE_ALLOWED_RUNTIMES")),
            verify_labels=os.environ.get("FA_NODE_VERIFY_LABELS", "1") not in {"0", "false"},
            # 生产入口才落盘（与 credential.json 同目录）；直接用构造器 = 内存态，测试不写盘。
            registry_path=os.path.join(state_dir, DEFAULT_REGISTRY_FILENAME),
        )

    def ws_url(self) -> str:
        if self.console_ws_url:
            base = self.console_ws_url.rstrip("/")
        else:
            base = self.console_url.rstrip("/")
            base = base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{base}/api/v1/control/connect/node"


class NodeControlClient:
    def __init__(
        self,
        config: NodeClientConfig | None = None,
        *,
        supervisor: Supervisor | None = None,
        backend: Any | None = None,
        provisioner: Provisioner | None = None,
        registry: RuntimeRegistry | None = None,
    ) -> None:
        self.config = config or NodeClientConfig.from_env()
        supervisor_config = SupervisorConfig.from_env()
        if not supervisor_config.node_id:
            supervisor_config.node_id = self.config.node_name
        self.supervisor = supervisor or Supervisor(
            supervisor_config, backend or resolve_backend()
        )
        self.backend = backend or self.supervisor.backend
        # v1.2 F1 W2-4：一 Node 多 Runtime 容器注册表（runtime_id → 容器名）。
        # 生产由 config.registry_path 落盘；测试/单容器部署为内存态。
        self.registry = registry if registry is not None else RuntimeRegistry(
            self.config.registry_path or None,
            node_id=supervisor_config.node_id or self.config.node_name,
        )
        if self.supervisor.config.registry is None:
            self.supervisor.config.registry = self.registry
        # v1.2 F1 W2-3：provisioning 编排（阶段/幂等/回滚/容量），控制面唯一入口
        self.provisioner = provisioner or Provisioner(
            self.backend,
            node_id=supervisor_config.node_id or self.config.node_name,
            config=ProvisionerConfig.from_env(),
            policy=getattr(self.backend, "policy", None) or ProvisionPolicy.from_env(),
            health_checker=self.supervisor.health_checker,
            # 容量口径 = 本 Node 受管 Runtime 数（注册表，设计 §4.5）；容器在别处被删时
            # 由 deprovision / reconcile 收敛，不靠猜。
            capacity_source=self.registry.count,
        )
        self.node_id: str | None = None
        self.credential: str | None = None
        self.connected = False
        self.executed: dict[str, list[dict[str, Any]]] = {}
        self.rejections: list[dict[str, Any]] = []
        self.executed_count = 0
        self._stop = asyncio.Event()
        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._seq = 0
        self._window = SequenceWindow()
        self._cache: dict[str, str] = {}
        self._heartbeat_task: asyncio.Task | None = None
        self._rx_task: asyncio.Task | None = None
        self._credential_file = None

    # --- 容器后端遥测（v1.2 OBS N1）---
    async def _telemetry_payload(self) -> dict[str, Any]:
        """注册 / HELLO 共享的遥测载荷：真实能力集 + ``docker_tls`` 摘要。

        心跳只需要 ``docker_tls``，但也走同一个 :func:`docker_tls_summary`，
        保证「注册、HELLO、心跳、``/ready``」四处对同一状态口径一致。
        """
        payload: dict[str, Any] = {"capabilities": node_capabilities(self.backend)}
        summary = await docker_tls_summary(self.backend)
        if summary is not None:
            payload["docker_tls"] = summary
        return payload

    # --- 生命周期 ---
    async def run_forever(self) -> None:
        backoff = self.config.reconnect_base_seconds
        while not self._stop.is_set():
            try:
                await self._ensure_enrolled()
                await self._connect_once()
                backoff = self.config.reconnect_base_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("node control 连接失败: %s", exc)
                self.connected = False
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, self.config.reconnect_max_seconds)

    async def stop(self) -> None:
        self._stop.set()
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        if self._rx_task:
            self._rx_task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # pragma: no cover
                pass

    # --- 注册 ---
    async def _ensure_enrolled(self) -> None:
        from pathlib import Path

        credential_path = Path(self.config.state_dir) / "credential.json"
        if self.credential and self.node_id:
            return
        if credential_path.exists():
            try:
                stored = json.loads(credential_path.read_text(encoding="utf-8"))
                self.credential = stored.get("credential")
                self.node_id = stored.get("node_id")
            except (OSError, ValueError):
                pass
        if self.credential and self.node_id:
            return
        if not self.config.enrollment_token:
            raise RuntimeError("缺少 Node 凭证且未提供 FA_NODE_ENROLLMENT_TOKEN")
        enroll_payload: dict[str, Any] = {
            "enrollment_token": self.config.enrollment_token,
            "name": self.config.node_name,
            "host_label": self.config.host_label,
            "version": NODE_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            # v1.2 OBS N1：能力集按真实后端推导（未配 Docker API 不得照报 docker_api）
            # + docker_tls 摘要（TLS 后端状态不再只存在于 node 容器内）
            **await self._telemetry_payload(),
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{self.config.console_url.rstrip('/')}/api/v1/enroll/node",
                json=enroll_payload,
            )
        if response.status_code >= 400:
            raise RuntimeError(f"Node 注册失败 HTTP {response.status_code}: {response.text[:200]}")
        data = response.json()["data"]
        self.node_id = str(data["node"]["id"])
        self.credential = str(data["device_credential"]["device_credential"])
        credential_path.parent.mkdir(parents=True, exist_ok=True)
        credential_path.write_text(
            json.dumps(
                {"node_id": self.node_id, "credential": self.credential, "issued_at": utc_now()}
            ),
            encoding="utf-8",
        )
        try:
            os.chmod(credential_path, 0o600)
        except OSError:  # pragma: no cover
            pass
        logger.info("node enrolled id=%s", self.node_id)

    # --- 连接 ---
    async def _connect_once(self) -> None:
        async with ws_connect(
            self.config.ws_url(),
            additional_headers={CREDENTIAL_HEADER: self.credential or ""},
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
            max_size=4 * 1024 * 1024,
        ) as ws:
            self._ws = ws
            self._seq = 0
            self._window = SequenceWindow()
            welcome: asyncio.Future = asyncio.get_running_loop().create_future()
            self._welcome_future = welcome
            self._rx_task = asyncio.create_task(self._receive_loop(ws))
            try:
                # v1.2 OBS N1：HELLO 带上真实能力集与 docker_tls 摘要（Console 落库）
                hello_payload: dict[str, Any] = {
                    "device_id": self.node_id,
                    "node_id": self.node_id,
                    "device_type": "node",
                    "version": NODE_VERSION,
                    "protocol_version": PROTOCOL_VERSION,
                    "components": {"supervisor": "ok"},
                    **await self._telemetry_payload(),
                }
                await self._send(
                    ws,
                    make_envelope(
                        EnvelopeType.HELLO,
                        payload=hello_payload,
                        node_id=self.node_id,
                    ),
                )
                welcome_payload = (await asyncio.wait_for(welcome, timeout=10)).payload
                interval = float(
                    welcome_payload.get("heartbeat_interval_seconds")
                    or self.config.heartbeat_interval_seconds
                )
                self.connected = True
                logger.info("node online id=%s heartbeat=%.1fs", self.node_id, interval)
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws, max(0.2, interval)))
                await self._rx_task
            finally:
                self.connected = False
                if self._heartbeat_task:
                    self._heartbeat_task.cancel()
                    self._heartbeat_task = None
                self._ws = None

    async def _receive_loop(self, ws: Any) -> None:
        while True:
            raw = await ws.recv()
            try:
                envelope = Envelope.parse(raw)
            except EnvelopeError as exc:
                logger.warning("node 收到非法消息: %s", exc)
                continue
            await self._handle(ws, envelope)

    async def _handle(self, ws: Any, envelope: Envelope) -> None:
        if envelope.type in (EnvelopeType.ACK, EnvelopeType.NACK):
            return
        if envelope.type == EnvelopeType.WELCOME:
            if not self._welcome_future.done():
                self._welcome_future.set_result(envelope)
            return
        if envelope.type != EnvelopeType.NODE_OPERATION:
            await self._send(
                ws,
                build_ack(
                    acked_message_id=envelope.message_id,
                    ok=False,
                    error_code=ErrorCode.UNSUPPORTED_TYPE,
                    message=f"Node 不接受 {envelope.type.value}",
                    node_id=self.node_id,
                    correlation_id=envelope.correlation_id,
                ),
            )
            return

        operation_id = str(envelope.payload.get("operation_id") or envelope.correlation_id or "")
        # 幂等：同一 operation_id 已执行过 → 只回放既有阶段
        if operation_id and operation_id in self.executed:
            await self._send(
                ws,
                build_ack(
                    acked_message_id=envelope.message_id,
                    ok=True,
                    result={"operation_id": operation_id, "replayed": True},
                    node_id=self.node_id,
                    correlation_id=operation_id,
                ),
            )
            for progress in self.executed[operation_id]:
                await self._send(ws, make_envelope(
                    EnvelopeType.OPERATION_PROGRESS, payload=progress,
                    node_id=self.node_id, correlation_id=operation_id,
                ))
            return

        action = str(envelope.payload.get("operation_type") or "")
        runtime_id = str(envelope.payload.get("runtime_id") or "")
        rejection = self._precheck(action, runtime_id, envelope.payload)
        if rejection is not None:
            self.rejections.append({"operation_id": operation_id, **rejection})
            await self._send(
                ws,
                build_ack(
                    acked_message_id=envelope.message_id,
                    ok=False,
                    error_code=rejection["code"],
                    message=rejection["message"],
                    node_id=self.node_id,
                    correlation_id=operation_id,
                ),
            )
            return

        await self._send(
            ws,
            build_ack(
                acked_message_id=envelope.message_id,
                ok=True,
                result={"operation_id": operation_id, "accepted": True},
                node_id=self.node_id,
                correlation_id=operation_id,
            ),
        )
        asyncio.create_task(self._execute(ws, operation_id, action, envelope.payload))

    def _precheck(
        self, action: str, runtime_id: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        if action not in ALLOWED_ACTIONS:
            return {"code": ErrorCode.COMMAND_REJECTED,
                    "message": f"动作不在白名单: {action}"}
        forbidden = {"command", "cmd", "shell", "compose_file", "image", "args"} & set(payload)
        if forbidden:
            return {"code": ErrorCode.COMMAND_REJECTED,
                    "message": f"拒绝参数透传: {sorted(forbidden)}"}
        if not runtime_id:
            return {"code": ErrorCode.INVALID_PAYLOAD, "message": "缺少 runtime_id"}
        if not is_runtime_allowed(
            runtime_id,
            self.config.allowed_runtime_ids or None,
            registry_ids=self.registry.ids(),
        ):
            return {"code": ErrorCode.UNAUTHORIZED,
                    "message": f"Runtime {runtime_id} 不在本 Node 归属白名单"}
        # v1.2 F1 W2-7：provision/deprovision 段先过共享线协议 schema
        # （``shared/protocols/provisioning.py``，与 Console 组装端同源）：
        # 未知键 / 类型不符 / 缺必填 一律在 ACK 前拒绝（fail-closed），
        # 不让未知键流到 provisioner/supervisor 里再各判一遍。
        if action in provisioning_protocol.CONTAINER_OPERATION_TYPES:
            try:
                provisioning_protocol.validate_section(action, payload.get(action))
            except provisioning_protocol.ProvisionProtocolError as exc:
                return {"code": ErrorCode.COMMAND_REJECTED,
                        "message": f"{exc.code}: {exc}"}
        if action == "provision":
            # v1.2 F1 W2-3：provision 是**创建**路径 —— 不校验「容器必须已存在」的归属
            # Label（容器还不存在），改为创建前 payload 白名单校验 + 创建后 create 时
            # 由 Provisioner 用 expected_labels() 强制 Label（W2-2 同源校验）。
            try:
                self.provisioner.validate_provision(
                    payload.get("provision"), runtime_id=runtime_id, node_id=self.node_id or ""
                )
            except ProvisionRejected as exc:
                return {"code": ErrorCode.COMMAND_REJECTED,
                        "message": f"{exc.code}: {exc}"}
            return None
        if self.config.verify_labels:
            inspect = getattr(self.backend, "inspect", None)
            if inspect is not None:
                return None  # 归属 Label 校验在 _execute 中异步执行
            return {"code": ErrorCode.COMMAND_REJECTED,
                    "message": "容器后端不支持归属 Label 校验"}
        return None

    async def _execute_container_action(
        self, action: str, runtime_id: str, payload: dict[str, Any]
    ) -> Any:
        """生命周期动作的寻址 → 归属校验 → 执行（``deprovision`` 有无容器两种收敛）。

        v1.2 W4-FIX P2-2b（fail-closed 前提下的死锁修复）：原来「无容器 Runtime」的
        deprovision 会被两道闸拦死 ——

        1. 注册表未命中且没有单容器回落 → ``RUNTIME_NOT_MANAGED`` 拒绝；
        2. 有单容器回落时，回落容器其实是**别的 Runtime 的容器** → 归属校验拒绝。

        两种情况 Console 都拿不到「清理完成」，Runtime 卡在软注销态、容量释放不了，
        形成 provision 死锁。修复口径：**没有属于本 Runtime 的容器 = 没有可删对象**，
        按幂等成功收敛且**绝不调用任何后端删除**（有主容器时归属校验仍 fail-closed）。
        结果里带 ``manual_command``，运维仍可据此人工清理残留。
        """
        try:
            target = self.supervisor.resolve_target(runtime_id)
        except CommandRejected as exc:
            if action == "deprovision" and str(exc).startswith(CODE_RUNTIME_NOT_MANAGED):
                return self.supervisor.deprovision_container_absent(
                    ContainerTarget(
                        container="", health_url="", source="absent", runtime_id=runtime_id
                    ),
                    reason=f"{CODE_RUNTIME_NOT_MANAGED}: {exc}",
                )
            raise
        if self.config.verify_labels:
            foreign_owner = await self._foreign_runtime_owner(action, runtime_id, target)
            if foreign_owner is not None:
                return self.supervisor.deprovision_container_absent(
                    target,
                    reason=(
                        f"回落容器 {target.container} 的归属 Label 指向 Runtime {foreign_owner}，"
                        f"不是目标 {runtime_id}：归属校验不通过，已跳过删除"
                    ),
                    foreign_container=target.container,
                    foreign_runtime_id=foreign_owner,
                )
            # 与 HTTP 旁路共用同一套「inspect + 归属校验 + 错误面收敛」：
            # 404（容器不存在）→ CommandRejected → 拒绝回执；
            # 连接/TLS/其它非 2xx → BackendUnavailable → reconcile_required。
            # deprovision 允许容器已不存在（幂等清理），但仍逐容器校验 Label。
            await ensure_container_owned(
                self.backend,
                target.container,
                node_id=self.node_id or "",
                runtime_id=runtime_id,
                allow_missing=action == "deprovision",
            )
        if payload.get("reconcile"):
            return await self.supervisor.execute("reconcile", target=target)
        params: dict[str, Any] = {"grace_period_seconds": payload.get("grace_period_seconds")}
        for key in ("target_image", "backup_id", "reason",
                    "require_healthy_after", "skip_backup", "deprovision"):
            if key in payload:
                params[key] = payload[key]
        return await self.supervisor.execute(action, params=params, target=target)

    async def _foreign_runtime_owner(
        self, action: str, runtime_id: str, target: ContainerTarget
    ) -> str | None:
        """deprovision + 单容器回落：回落容器归属**别的** Runtime 时返回其 runtime_id。

        只读探测（``inspect_container_labels``）。容器没有 runtime_id Label / 属于目标
        Runtime / 容器不存在 → ``None``（交给 ``ensure_container_owned`` 按原口径处理，
        该拒绝就拒绝，绝不因为「探测不到」而放宽）。
        """
        if action != "deprovision" or target.source != "fallback":
            return None
        if getattr(self.backend, "inspect", None) is None:
            return None
        labels = await inspect_container_labels(self.backend, target.container)
        owner = str((labels or {}).get(LABEL_RUNTIME_ID) or "")
        if owner and owner != runtime_id:
            return owner
        return None

    async def _execute(
        self, ws: Any, operation_id: str, action: str, payload: dict[str, Any]
    ) -> None:
        runtime_id = str(payload.get("runtime_id") or "")
        progressed: list[dict[str, Any]] = []
        try:
            if action == "provision":
                # v1.2 F1 W2-3：provision 走 Provisioner（阶段编排/幂等/回滚/容量），
                # 不走 Supervisor；阶段事件与最终结果复用下方同一套上报格式。
                result = await self.provisioner.provision(
                    payload.get("provision"),
                    runtime_id=runtime_id,
                    node_id=self.node_id or "",
                )
                # v1.2 F1 W2-4：provision 成功即登记 runtime_id → 容器名（多 Runtime 寻址）。
                if result.ok:
                    result = self._record_provision_binding(result, runtime_id)
            else:
                # v1.2 F1 W2-4：先按 runtime_id 找到**唯一**容器（注册表 → 单容器回落 →
                # RUNTIME_NOT_MANAGED）；找不到就拒绝，绝不默认操作单容器配置里的那个。
                # v1.2 W4-FIX P2-2b：deprovision 例外 —— 没有可寻址容器时按幂等成功收敛
                # （见 ``_execute_container_action``），否则无容器 Runtime 永远无法释放。
                result = await self._execute_container_action(action, runtime_id, payload)
            self.executed_count += 1
            for report in result.phases:
                progress = {
                    "operation_id": operation_id,
                    "runtime_id": runtime_id,
                    "phase": report.phase,
                    "status": report.status,
                    "message": report.message,
                    "at": report.at,
                }
                progressed.append(progress)
                await self._send(
                    ws,
                    make_envelope(
                        EnvelopeType.OPERATION_PROGRESS, payload=progress,
                        node_id=self.node_id, correlation_id=operation_id,
                    ),
                )
            final_status = "succeeded" if result.ok else "failed"
            final_phase = "completed" if result.ok else "failed"
            if not result.ok and result.error == "reconcile_required":
                final_status = "reconcile_required"
                final_phase = "reconcile_required"
            final = {
                "operation_id": operation_id,
                "runtime_id": runtime_id,
                "phase": final_phase,
                "status": final_status,
                "message": result.error or "ok",
                "at": utc_now(),
                "details": result.details,
            }
            progressed.append(final)
            await self._send(
                ws,
                make_envelope(
                    EnvelopeType.OPERATION_PROGRESS, payload=final,
                    node_id=self.node_id, correlation_id=operation_id,
                ),
            )
            self.executed[operation_id] = progressed
        except BackendUnavailable as exc:
            self._record_uncertain(ws, operation_id, runtime_id, "BACKEND_UNAVAILABLE", str(exc))
        except CommandRejected as exc:
            self._record_rejection(ws, operation_id, runtime_id, str(exc))
        except Exception as exc:  # 结果不确定 → reconcile_required（OPS-007）
            logger.exception("node operation failed id=%s", operation_id)
            self._record_uncertain(
                ws, operation_id, runtime_id, "OPERATION_UNCERTAIN", f"{type(exc).__name__}: {exc}"
            )

    def _record_provision_binding(self, result: Any, runtime_id: str) -> Any:
        """provision 成功后把 ``runtime_id → 容器`` 写进注册表（设计 §4.5）。

        写盘失败 = 容器在跑但本 Node 无法再寻址它，属**必须暴露**的失败：
        把结果翻成 failed（``RUNTIME_REGISTRY_FAILED``）并提示人工对账，
        绝不谎报 succeeded（否则 Console 会以为生命周期可用）。
        """
        container = str((result.details or {}).get("container") or "")
        if not container:
            return result
        health_url = (result.details or {}).get("health_url") or None
        try:
            self.registry.register(runtime_id, container, health_url=str(health_url) if health_url else None)
        except RuntimeRegistryError as exc:
            logger.error(
                "provision 成功但注册表写入失败 runtime_id=%s container=%s: %s",
                runtime_id, container, exc,
            )
            result.ok = False
            result.error = CODE_REGISTRY_FAILED
            result.error_code = CODE_REGISTRY_FAILED
            result.message = f"{CODE_REGISTRY_FAILED}: {exc}"
            details = dict(result.details or {})
            details.update({"requires_reconcile": True, "registry_error": str(exc)})
            result.details = details
            result.phases.append(
                ProvisionPhase(
                    phase=PROVISION_PHASE_FAILED,
                    status="failed",
                    message=f"{CODE_REGISTRY_FAILED}: {exc}",
                    at=utc_now(),
                )
            )
        return result

    def _record_uncertain(
        self, ws: Any, operation_id: str, runtime_id: str, code: str, message: str
    ) -> None:
        payload = {
            "operation_id": operation_id,
            "runtime_id": runtime_id,
            "phase": "reconcile_required",
            "status": "reconcile_required",
            "message": f"{code}: {message}",
            "at": utc_now(),
        }
        self.executed[operation_id] = [payload]
        self.rejections.append({"operation_id": operation_id, "code": code, "message": message})
        asyncio.create_task(
            self._send(
                ws,
                make_envelope(
                    EnvelopeType.OPERATION_PROGRESS, payload=payload,
                    node_id=self.node_id, correlation_id=operation_id,
                ),
            )
        )

    def _record_rejection(
        self, ws: Any, operation_id: str, runtime_id: str, message: str
    ) -> None:
        payload = {
            "operation_id": operation_id,
            "runtime_id": runtime_id,
            "phase": "rejected",
            "status": "failed",
            "message": f"COMMAND_REJECTED: {message}",
            "at": utc_now(),
        }
        self.executed[operation_id] = [payload]
        self.rejections.append({"operation_id": operation_id, "code": "COMMAND_REJECTED",
                                "message": message})
        asyncio.create_task(
            self._send(
                ws,
                make_envelope(
                    EnvelopeType.OPERATION_PROGRESS, payload=payload,
                    node_id=self.node_id, correlation_id=operation_id,
                ),
            )
        )

    async def _heartbeat_loop(self, ws: Any, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                # v1.2 OBS N1：心跳持续上报 docker_tls 摘要（TLS 材料可能就地修好/坏掉）
                payload: dict[str, Any] = {
                    "status": "online",
                    "version": NODE_VERSION,
                    "components": {"supervisor": "ok"},
                    "container": self.supervisor.config.container,
                    # v1.2 F1 W2-7：能力随心跳持续上报（注册/HELLO/心跳三处同源），
                    # 让 Console 在进程重启/升级后无需等下一次 HELLO 就能收敛能力判断。
                    # 合入 N1 后走 ``node_capabilities()``：无容器后端时既不报
                    # ``docker_api`` 也不报 ``container_provision``。
                    "capabilities": node_capabilities(self.backend),
                }
                tls_summary = await docker_tls_summary(self.backend)
                if tls_summary is not None:
                    payload["docker_tls"] = tls_summary
                await self._send(
                    ws,
                    make_envelope(
                        EnvelopeType.HEARTBEAT,
                        payload=payload,
                        node_id=self.node_id,
                    ),
                )
            except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
                if isinstance(exc, asyncio.CancelledError):
                    raise

    async def _send(self, ws: Any, envelope: Envelope) -> None:
        async with self._send_lock:
            self._seq += 1
            envelope = envelope.model_copy(
                update={"sequence": self._seq, "sent_at": rfc3339(datetime.now(timezone.utc))}
            )
            await ws.send(envelope.wire())
