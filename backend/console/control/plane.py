"""控制面调度循环：以 SQLite 为准，驱动配置下发 / Operation / 测试 Job。

HTTP 接口只负责写数据库（如发布配置、创建 Operation/Test），本调度器周期性读取
数据库并向下游设备下发命令；设备上报的进度/结果再写回数据库（需求 §7.6）。

失败语义（OPS-005~007）：
- 命令 ACK 超时 / 设备断连 → Operation ``unknown``；
- 重试次数耗尽或设备长期离线 → ``reconcile_required``（绝不假装成功）；
- Runtime 崩溃后 Node 仍可执行 restart/reconcile（节点独立进程）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from console.control.hub import CommandTimeout, ControlHub, DeviceOffline
from console.db.base import begin_immediate
from console.db.models import (
    ConfigAssignment,
    ConfigVersion,
    ControlMessage,
    Node,
    Operation,
    Runtime,
    TestRun,
)
from console.services import (
    canary_service,
    config_service,
    deprovision_service,
    operation_service,
    provision_service,
    provisioning_fallback,
    test_service,
)
from shared.protocols import provisioning as provisioning_protocol
from shared.protocols.envelope import EnvelopeType

logger = logging.getLogger("flashagent.console.control.plane")


def _canary_confined(confinement: list[dict[str, Any]], runtime: Runtime) -> bool:
    """灰度批次门控（CFG-008 / B-1 + MAJOR-N1）：活跃灰度的**成员**只对已确认批次下发。

    返回 True 表示「此刻不许下发」。门控按**成员**而不是按「版本」匹配：
    灰度活跃期间，成员的 desired 无论指向哪个版本（目标版本、后发布的新版本、
    任何被改写/被 apply 的版本），只要不在本次允许下发面里就一律不下发 ——
    否则「发布另一个版本」就能凭版本不匹配整体绕开批次门控（R2 MAJOR-N1）。
    爆炸半径只由灰度批次决定，与发布次数/版本数量无关。
    """
    for entry in confinement:
        if runtime.id not in entry["members"]:
            continue
        return runtime.id not in entry["allowed"]
    return False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _manual_fallback_for(
    operation: Operation, error_code: str, message: str
) -> tuple[str, dict[str, Any]]:
    """失败终态的人工出口 + 文案（v1.2 W4-FIX P2-1，实现见 provisioning_fallback）。

    设计 §4.7/§7：**失败即可自助恢复** —— 任何 provision/deprovision 失败终态都必须
    给出人工出口，而不是只有「旧 Node 不认识操作」这一种。``code`` 保留节点原始码
    （P3-3，见 ``node_error_code``），这样前端失败块显示 ``PROVISION_IMAGE_REJECTED``
    而不是被 ``COMMAND_REJECTED`` 冲掉。
    """
    return provisioning_fallback.fallback_for(operation, error_code, message)


def _map_node_rejection(
    operation: Operation, error_code: str, message: str
) -> tuple[str, str, dict[str, Any] | None]:
    """把 Node 的 NACK/失败回执收敛成 ``(code, error_message, manual_fallback|None)``。

    两类路径：

    1. **旧 Node 降级**（v1.2 F1 W2-7，设计 §7）：旧 Node 不认识 ``provision``/
       ``deprovision`` —— 极老实现回 ``UNSUPPORTED_TYPE``，pre-W2 实现回
       ``COMMAND_REJECTED`` +「动作不在白名单」。两者映射成
       ``NODE_PROVISION_UNSUPPORTED``（**不崩、不伪装成可重试**），并给出人工回退出口。
       这一段行为**保持不变**（W4-FIX 明确不回退既有降级）。
    2. **其它失败**（v1.2 W4-FIX P2-1/P3-3）：镜像白名单拒绝、参数非法、归属不符、
       容量超限…… 这些是**可修复的真实失败**，原样保留节点原始码，并同样写
       ``manual_fallback`` —— 前端失败页据此渲染引导/命令，运维不必自己去猜入口。
    """
    operation_type = operation.operation_type or "provision"
    mapped = provisioning_protocol.classify_rejection(
        operation_type=operation_type,
        error_code=error_code,
        message=message,
    )
    if mapped is not None:
        fallback = provisioning_protocol.manual_fallback(
            operation_type=operation_type,
            runtime_id=operation.runtime_id,
            error_code=mapped,
            detail=message,
        )
        text = provisioning_protocol.rejection_message(
            operation_type=operation_type,
            error_code=mapped,
            detail=message,
            runtime_id=operation.runtime_id,
        )
        return mapped, text, fallback
    if operation_type not in provisioning_protocol.CONTAINER_OPERATION_TYPES:
        return error_code, message, None
    code = provisioning_protocol.node_error_code(error_code=error_code, message=message) or error_code
    text, fallback = _manual_fallback_for(operation, code or "COMMAND_REJECTED", message)
    return code, text, fallback


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class CommandSpec:
    kind: str  # config | operation | test
    key: str
    device_type: str
    device_id: str
    message_type: str
    payload: dict[str, Any]
    correlation_id: str | None = None
    ttl_seconds: int | None = None
    operation_id: str | None = None
    test_run_id: str | None = None
    version_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


class ControlPlane:
    def __init__(self, session_factory: Any, settings: Any, hub: ControlHub) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.hub = hub
        self._inflight: dict[str, asyncio.Task] = {}
        self._attempts: dict[str, int] = {}
        #: DEF-006：ACK/失败结果**落库失败**时，把终态挂在这里，由下一次 tick 重试落库，
        #: 避免 test run 因为一次写锁失败而长时间停在 running（in_flight_tasks 也跟着错）。
        self._pending_test_failures: dict[str, tuple[str, str]] = {}
        self._stop_event = asyncio.Event()
        self._runner: asyncio.Task | None = None
        self.tick_count = 0

    # --- 生命周期 ---
    async def start(self) -> None:
        if self._runner is not None and not self._runner.done():
            return
        self._stop_event.clear()
        self._runner = asyncio.create_task(self.run_forever(), name="control-plane")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._runner is not None:
            self._runner.cancel()
            try:
                await self._runner
            except (asyncio.CancelledError, Exception):
                pass
            self._runner = None
        for task in list(self._inflight.values()):
            task.cancel()
        self._inflight.clear()

    async def run_forever(self) -> None:
        interval = max(0.05, float(self.settings.control_tick_interval_seconds))
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - 调度循环必须活下去
                logger.exception("control plane tick failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    # --- 单次调度 ---
    async def tick(self) -> list[CommandSpec]:
        self.tick_count += 1
        specs = await asyncio.to_thread(self._collect_work)
        launched: list[CommandSpec] = []
        for spec in specs:
            if spec.key in self._inflight:
                continue
            task = asyncio.create_task(self._dispatch(spec), name=f"cmd:{spec.key}")
            self._inflight[spec.key] = task
            task.add_done_callback(lambda _t, key=spec.key: self._inflight.pop(key, None))
            launched.append(spec)
        return launched

    async def wait_idle(self, timeout: float = 10.0) -> None:
        pending = [task for task in self._inflight.values() if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    # --- 采集待办（线程中执行） ---
    def _collect_work(self) -> list[CommandSpec]:
        specs: list[CommandSpec] = []
        db = self.session_factory()
        try:
            # C-01/C-02：tick 一定会写（离线扫描、消息清理、配置下发状态、测试重投）。
            # 必须一开始就取写闸 + ``BEGIN IMMEDIATE``：若先做 SELECT 再在 flush 时升级，
            # 会以 deferred 快照去抢写锁，与 API/心跳的写事务并发时直接
            # ``database is locked``（E2E 实测 control plane tick failed）。
            begin_immediate(db)
            self._sweep_offline(db)
            self._prune_messages(db)
            self._sweep_stale_operations(db)
            specs.extend(self._collect_config_pushes(db))
            specs.extend(self._collect_operations(db))
            specs.extend(self._collect_tests(db))
            db.commit()
            return specs
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _sweep_offline(self, db: Any) -> None:
        threshold = float(self.settings.control_offline_threshold_seconds)
        cutoff = _now() - timedelta(seconds=threshold)
        for runtime in db.query(Runtime).filter(Runtime.status.in_(["online", "degraded"])).all():
            if not self.hub.is_online("runtime", runtime.id):
                runtime.status = "offline"
                runtime.updated_at = config_service.utc_now()
                db.add(runtime)
                continue
            seen = _parse(runtime.last_seen_at)
            if seen is not None and seen < cutoff:
                runtime.status = "offline"
                runtime.updated_at = config_service.utc_now()
                db.add(runtime)
        for node in db.query(Node).filter(Node.status.in_(["online", "degraded"])).all():
            seen = _parse(node.last_seen_at)
            if not self.hub.is_online("node", node.id) or (seen and seen < cutoff):
                node.status = "offline"
                node.updated_at = config_service.utc_now()
                db.add(node)

        # 长时间卡在 applying 的分配 → 回到 pending 以便重试（不假装成功）
        stale = _now() - timedelta(seconds=max(10, self.settings.control_command_ttl_seconds * 3))
        for assignment in db.query(ConfigAssignment).filter(
            ConfigAssignment.reconcile_status == "applying"
        ).all():
            updated = _parse(assignment.updated_at)
            if updated and updated < stale:
                assignment.reconcile_status = "pending"
                assignment.updated_at = config_service.utc_now()
                db.add(assignment)

    def _prune_messages(self, db: Any) -> None:
        # 每个 tick 都 DELETE 会产生无谓写事务（默认 80ms 一次），在 SQLite 单写入者下
        # 持续与心跳/遥测/HTTP 抢写锁；保留期是分钟级，5s 一次的粒度完全够用。
        now = time.monotonic()
        if now - getattr(self, "_last_prune_at", 0.0) < 5.0:
            return
        self._last_prune_at = now
        cutoff = _now() - timedelta(seconds=max(60, self.settings.control_message_retention_seconds))
        db.query(ControlMessage).filter(
            ControlMessage.received_at < cutoff.isoformat().replace("+00:00", "Z")
        ).delete(synchronize_session=False)
        db.flush()

    def _sweep_stale_operations(self, db: Any) -> None:
        """接受的命令长时间无进度 → unknown / reconcile_required。"""
        timeout = max(15, self.settings.control_command_ttl_seconds * 2)
        cutoff = _now() - timedelta(seconds=timeout)
        for operation in db.query(Operation).filter(
            Operation.status.in_(["accepted", "running"])
        ).all():
            reference = _parse(operation.started_at or operation.created_at)
            if not reference or reference >= cutoff:
                continue
            if operation.operation_type.startswith("config_"):
                params = operation_service.request_params(operation)
                version_id = str(params.get("config_version_id") or params.get("target_version_id") or "")
                runtime = db.get(Runtime, operation.runtime_id) if operation.runtime_id else None
                target_ids = operation_service.operation_version_ids(operation)
                if runtime is not None and version_id and runtime.applied_version_id == version_id:
                    operation_service.transition(
                        db, operation, "succeeded", phase="applied", message="配置已应用"
                    )
                elif (
                    runtime is not None
                    and runtime.desired_version_id
                    and target_ids
                    and runtime.desired_version_id not in target_ids
                ):
                    # DEF-006R：目标版本已被后续发布/回滚覆盖 —— 本次操作的成败永远
                    # 无法再确认。继续留在非终态会让 ``in_flight_tasks`` 永久 >0，
                    # 卡住「重启/升级前 in_flight 必须为 0」的门禁，因此以**终态**
                    # timed_out 收敛（error_code 说明是「被覆盖」而不是设备失败）。
                    operation_service.transition(
                        db, operation, "timed_out", phase="superseded",
                        error_code="SUPERSEDED",
                        error_message="配置目标已被后续版本覆盖，本次操作不再单独结算",
                        message="目标版本已被后续配置覆盖，按超时终态收敛",
                    )
                else:
                    operation_service.mark_unknown(db, operation, "配置应用超时未回报结果")
                continue
            operation_service.mark_unknown(db, operation, "设备在超时时间内未上报进度")
            self._attempts[operation.id] = self._attempts.get(operation.id, 0) + 1
            if self._attempts[operation.id] >= int(self.settings.control_max_attempts):
                operation_service.mark_reconcile_required(
                    db, operation, "多次下发未获得确定结果"
                )
        for operation in db.query(Operation).filter(Operation.status == "unknown").all():
            reference = _parse(operation.started_at or operation.created_at)
            if not reference or reference >= cutoff - timedelta(seconds=timeout):
                continue
            if operation.operation_type.startswith("config_"):
                # DEF-006R：历史遗留的 config_* 卡在 unknown 且目标已被覆盖时，
                # 同样按终态收敛（否则 unknown 一直计入 in_flight_tasks）。
                runtime = db.get(Runtime, operation.runtime_id) if operation.runtime_id else None
                target_ids = operation_service.operation_version_ids(operation)
                if (
                    runtime is not None
                    and runtime.desired_version_id
                    and target_ids
                    and runtime.desired_version_id not in target_ids
                ):
                    operation_service.transition(
                        db, operation, "timed_out", phase="superseded",
                        error_code="SUPERSEDED",
                        error_message="配置目标已被后续版本覆盖，本次操作不再单独结算",
                        message="目标版本已被后续配置覆盖，按超时终态收敛",
                    )
                    continue
            if operation.operation_type.startswith("config_") and not operation.status == "unknown":
                continue
            if self._attempts.get(operation.id, 0) >= int(self.settings.control_max_attempts):
                operation_service.mark_reconcile_required(
                    db, operation, "重试次数耗尽，需人工对账"
                )
        # DEF-006：截止时间 = 请求超时 + 宽限（不再 2×timeout+10）；queued 同样兜底，
        # 控制消息落库失败/设备无回报时 in_flight_tasks 能及时回到 0。
        test_service.sweep_expired(db)
        self._retry_pending_test_failures(db)

    def _retry_pending_test_failures(self, db: Any) -> None:
        for run_id, (code, message) in list(self._pending_test_failures.items()):
            run = db.get(TestRun, run_id)
            if run is None or run.status in test_service.TEST_TERMINAL:
                self._pending_test_failures.pop(run_id, None)
                continue
            test_service.mark_failed(db, run, message, code)
            self._pending_test_failures.pop(run_id, None)
            logger.warning("测试终态延迟落库成功 run=%s code=%s", run_id, code)

    def _collect_config_pushes(self, db: Any) -> list[CommandSpec]:
        specs: list[CommandSpec] = []
        # AUD-005：``degraded`` 的 Runtime 控制连接仍在（``_sweep_offline`` 已把真正
        # 断连的置 offline），必须继续下发配置 —— 否则一份坏配置把 Runtime 打成
        # degraded 后，Console 再也不下发修复版本，rollback/reapply 同样卡死，
        # 形成「不自愈死锁」。offline 依然不下发（设备收不到命令）。
        runtimes = db.query(Runtime).filter(
            Runtime.status.in_(["online", "degraded"])
        ).all()
        # CFG-008 / B-1：活跃灰度只向已确认批次下发（发布扇出的 desired 会被门控挡住）。
        confinement = canary_service.dispatch_confinement(db)
        for runtime in runtimes:
            if not runtime.desired_version_id:
                continue
            if runtime.applied_version_id == runtime.desired_version_id:
                continue
            if confinement and _canary_confined(confinement, runtime):
                logger.info(
                    "灰度门控：跳过未确认成员 runtime=%s desired=%s",
                    runtime.id, runtime.desired_version_id,
                )
                continue
            assignment = config_service.ensure_assignment(db, runtime.id)
            if assignment.reconcile_status == "applying":
                continue
            # MAJOR-1（AUD-005 审查 R1）：设备**明确拒绝应用**（CONFIG_FAILED）后不能
            # 每 tick 重推同一版本 —— 那会无退避、无上限地重推，且每轮写 mark_failed +
            # config.apply.failed 审计（append-only 表被逐 tick 灌满）。
            # 现在按 (runtime, desired_version) 记失败次数：指数退避 + 上限，期望版本
            # 变化（新修复版/回滚）由 config_service 重置计数。
            skip, retry_reason = config_service.apply_retry_skip(
                assignment, runtime.desired_version_id, self.settings, now=_now()
            )
            if skip:
                if retry_reason == "retry_exhausted":
                    # 失败态已由 handlers 标记（last_error_code=APPLY_RETRY_EXHAUSTED(...)）；
                    # 这里只留一条 debug 级可观测记录，不再产生审计行。
                    logger.debug(
                        "配置重试已耗尽，停止对同一版本重推 runtime=%s desired=%s attempts=%s",
                        runtime.id, runtime.desired_version_id,
                        config_service.apply_attempts_for(
                            assignment, runtime.desired_version_id
                        ),
                    )
                else:
                    # 退避窗口内每个 tick 都会走到这里：用 DEBUG，避免把「等窗口过期」
                    # 变成另一处刷屏（审查关注的正是逐 tick 的写放大/日志放大）。
                    logger.debug(
                        "配置应用失败后退避中，跳过本轮下发 runtime=%s desired=%s attempts=%s",
                        runtime.id, runtime.desired_version_id,
                        config_service.apply_attempts_for(
                            assignment, runtime.desired_version_id
                        ),
                    )
                continue
            version = db.get(ConfigVersion, runtime.desired_version_id)
            if version is None or version.status != "published":
                continue
            manifest = config_service.desired_manifest(db, runtime.id)
            if manifest is None:
                continue
            assignment.reconcile_status = "applying"
            assignment.updated_at = config_service.utc_now()
            db.add(assignment)
            db.flush()
            if runtime.status == "degraded":
                # 可观测：degraded 下发是自愈路径，出问题时能从日志追到是哪次修复尝试。
                logger.info(
                    "向 degraded Runtime 下发配置（自愈）runtime=%s desired=%s applied=%s",
                    runtime.id, runtime.desired_version_id, runtime.applied_version_id,
                )
            specs.append(
                CommandSpec(
                    kind="config",
                    key=f"config:{runtime.id}:{version.id}",
                    device_type="runtime",
                    device_id=runtime.id,
                    message_type=EnvelopeType.CONFIG_DESIRED.value,
                    payload={"desired": manifest, **manifest},
                    correlation_id=version.id,
                    ttl_seconds=int(self.settings.control_command_ttl_seconds),
                    version_id=version.id,
                )
            )
        return specs

    def _collect_operations(self, db: Any) -> list[CommandSpec]:
        specs: list[CommandSpec] = []
        operations = db.query(Operation).filter(
            Operation.status.in_(["queued", "unknown"])
        ).all()
        for operation in operations:
            if operation.operation_type.startswith("config_"):
                # 配置应用由 CONFIG_DESIRED 通道驱动，不走 NODE_OPERATION
                continue
            runtime = db.get(Runtime, operation.runtime_id) if operation.runtime_id else None
            node_id = operation.node_id or (runtime.node_id if runtime else None)
            if not node_id:
                operation_service.mark_reconcile_required(db, operation, "Runtime 未绑定 Node")
                continue
            attempts = self._attempts.get(operation.id, 0)
            if operation.status == "unknown" and attempts >= int(
                self.settings.control_max_attempts
            ):
                operation_service.mark_reconcile_required(
                    db, operation, "重试次数耗尽，需人工对账"
                )
                continue
            if not self.hub.is_online("node", node_id):
                if operation.status == "queued":
                    operation_service.mark_unknown(db, operation, "Node 不在线")
                self._attempts[operation.id] = attempts + 1
                if self._attempts[operation.id] >= int(self.settings.control_max_attempts):
                    operation_service.mark_reconcile_required(db, operation, "Node 长期离线")
                continue
            params = operation_service.request_params(operation)
            payload = {
                "operation_id": operation.id,
                "operation_type": operation.operation_type,
                "runtime_id": operation.runtime_id,
                "grace_period_seconds": int(params.get("grace_period_seconds", 2)),
                "require_healthy_after": bool(params.get("require_healthy_after", True)),
                "reason": str(params.get("reason", ""))[:200],
                "reconcile": operation.status == "unknown",
            }
            for key in ("target_image", "backup_id"):
                if params.get(key):
                    payload[key] = str(params[key])[:300]
            if operation.operation_type == "provision":
                # v1.2 F1 W2-5：provision 段经白名单过滤后才下发（未知键不透传），
                # 一次性注册令牌由 provision_service 在**下发时**注入 env —— 令牌明文
                # 不进 DB/审计，只在 Console→Node 的加密 WSS 指令里出现一次（设计 §4.1）。
                section = provision_service.node_payload(db, operation, params)
                if section is None:
                    # 参数缺失 / 令牌签发失败：本 tick 不下发，下一 tick 重试（不假装成功）。
                    continue
                payload["provision"] = section
            elif operation.operation_type == "deprovision":
                # v1.2 F1 W2-6：deprovision 段同样只按白名单下发（container_name /
                # remove_volumes / volume_names）。没有令牌要注入，参数缺失即不合法。
                section = deprovision_service.node_payload(params)
                if section is None:
                    continue
                payload["deprovision"] = section
            if operation.operation_type in provisioning_protocol.CONTAINER_OPERATION_TYPES:
                # v1.2 F1 W2-7：下发前再过一次共享线协议 schema（与 Node ``_precheck``
                # 同源）。段被库里的脏数据写坏（未知键/类型不符）时**本 tick 就终结**，
                # 不再逐 tick 重试、也不把脏段送给 Node —— 失败码与人工出口写清。
                try:
                    provisioning_protocol.validate_section(
                        operation.operation_type, payload.get(operation.operation_type)
                    )
                except provisioning_protocol.ProvisionProtocolError as exc:
                    logger.warning(
                        "控制面拒绝下发非法 %s 段 operation=%s: %s",
                        operation.operation_type, operation.id, exc,
                    )
                    # v1.2 W4-FIX P2-1：库里的脏段同样是**失败终态**，也要给人工出口
                    # （否则前端失败页拿不到 manual_fallback，运维只能自己找入口）。
                    text, fallback = _manual_fallback_for(operation, exc.code, str(exc))
                    operation_service.transition(
                        db, operation, "failed", phase="params_rejected",
                        error_code=exc.code, error_message=text,
                        message=f"控制面拒绝下发：{exc}",
                    )
                    operation_service.record_result(
                        db, operation, {"manual_fallback": fallback}
                    )
                    continue
            specs.append(
                CommandSpec(
                    kind="operation",
                    key=f"operation:{operation.id}:{operation.status}:{attempts}",
                    device_type="node",
                    device_id=node_id,
                    message_type=EnvelopeType.NODE_OPERATION.value,
                    payload=payload,
                    correlation_id=operation.id,
                    ttl_seconds=max(30, int(self.settings.control_command_ttl_seconds)),
                    operation_id=operation.id,
                )
            )
        return specs

    def _collect_tests(self, db: Any) -> list[CommandSpec]:
        specs: list[CommandSpec] = []
        runs = db.query(TestRun).filter(TestRun.status == "queued").all()
        for run in runs:
            request = test_service.request_payload(run)
            runtime = db.get(Runtime, run.runtime_id)
            execution_profile = request.get("execution_profile")
            if execution_profile is not None and not test_service.supports_execution_profile(
                runtime
            ):
                test_service.mark_failed(
                    db,
                    run,
                    "Runtime 不支持 test_execution_profile",
                    "RUNTIME_CAPABILITY_UNSUPPORTED",
                )
                continue
            if not self.hub.is_online("runtime", run.runtime_id):
                continue
            payload = {
                "test_run_id": run.id,
                "level": run.level,
                "mode": run.mode,
                "prompt": request.get("prompt", ""),
                "tool_policy": request.get("tool_policy", "mock_write_tools"),
                "timeout_seconds": int(request.get("timeout_seconds", 40)),
                "save_transcript": bool(request.get("save_transcript", False)),
                "test_session_id": request.get("test_session_id"),
                "tools": request.get("tools") or [],
                # TEST-004：预置用例快照随请求下发（运行期据此走确定性场景 + 断言）
                "case_id": request.get("case_id"),
                "case": request.get("case") or None,
                # UI-12：候选策略随测试请求下发（运行期只在策略字段上覆盖生效配置）
                "runner_policy": request.get("runner_policy") or {},
                # FR-013：Dry Run / flash-vs-native 对比执行随控制消息下发
                "dry_run": bool(request.get("dry_run", False)),
                "compare_engines": request.get("compare_engines") or [],
                "applied_version_id": runtime.applied_version_id if runtime else None,
            }
            if execution_profile is not None:
                payload["execution_profile"] = execution_profile
                payload["synthetic_history"] = request.get("synthetic_history") or []
                if execution_profile == "runtime_equivalent":
                    payload.update(
                        {
                            "profile_id": request.get("profile_id"),
                            "profile_version": request.get("profile_version"),
                            "profile_digest": request.get("profile_digest"),
                            "config_version_id": request.get("config_version_id"),
                            "config_sha256": request.get("config_sha256"),
                            "applied_version_id": request.get("config_version_id"),
                        }
                    )
            test_service.mark_running(db, run)
            specs.append(
                CommandSpec(
                    kind="test",
                    key=f"test:{run.id}",
                    device_type="runtime",
                    device_id=run.runtime_id,
                    message_type=EnvelopeType.TEST_REQUEST.value,
                    payload=payload,
                    correlation_id=run.id,
                    ttl_seconds=max(30, int(request.get("timeout_seconds", 40)) + 10),
                    test_run_id=run.id,
                )
            )
        db.flush()
        return specs

    # --- 下发与结果落库 ---
    async def _dispatch(self, spec: CommandSpec) -> None:
        try:
            ack = await self.hub.send_command(
                spec.device_type,
                spec.device_id,
                spec.message_type,
                spec.payload,
                correlation_id=spec.correlation_id,
                ttl_seconds=spec.ttl_seconds,
            )
            await asyncio.to_thread(self._apply_ack, spec, ack.payload)
        except DeviceOffline:
            await asyncio.to_thread(self._apply_failure, spec, "device_offline",
                                    "设备控制连接不可用")
        except CommandTimeout:
            await asyncio.to_thread(self._apply_failure, spec, "ack_timeout",
                                    "命令 ACK 超时")
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            logger.exception("dispatch failed key=%s", spec.key)
            await asyncio.to_thread(self._apply_failure, spec, "dispatch_error",
                                    "命令下发异常")

    def _apply_ack(self, spec: CommandSpec, payload: dict[str, Any]) -> None:
        ok = bool(payload.get("ok"))
        error_code = str(payload.get("error_code") or "COMMAND_REJECTED")
        message = str(payload.get("message") or "")
        db = self.session_factory()
        try:
            # C-01/C-02：ACK 路径是写事务（Operation/TestRun/Assignment 状态迁移），
            # 先取写闸 + BEGIN IMMEDIATE，避免 flush 时以 deferred 快照升级写锁。
            begin_immediate(db)
            if spec.kind == "operation" and spec.operation_id:
                operation = db.get(Operation, spec.operation_id)
                if operation is None:
                    return
                if ok:
                    if operation.status not in operation_service.TERMINAL_STATUSES:
                        operation_service.transition(
                            db, operation, "accepted",
                            phase="dispatched", message="Node 已接收操作命令",
                        )
                else:
                    # v1.2 F1 W2-7：旧 Node 不认识 provision/deprovision 时降级为
                    # NODE_PROVISION_UNSUPPORTED + 人工回退出口，而不是把
                    # COMMAND_REJECTED/UNSUPPORTED_TYPE 原样丢给前端（设计 §7）。
                    effective_code, effective_message, fallback = _map_node_rejection(
                        operation, error_code, message
                    )
                    operation_service.transition(
                        db, operation, "failed", phase="rejected",
                        error_code=effective_code, error_message=effective_message,
                        message=f"Node 拒绝执行：{message}",
                    )
                    if fallback is not None:
                        operation_service.record_result(
                            db, operation, {"manual_fallback": fallback}
                        )
            elif spec.kind == "test" and spec.test_run_id:
                run = db.get(TestRun, spec.test_run_id)
                if run is not None and not ok:
                    # DEF-004/006：终态 + metrics.stage 同步，别留 running 僵尸。
                    test_service.mark_failed(db, run, message or error_code, error_code)
            elif spec.kind == "config" and spec.version_id:
                if not ok:
                    assignment = config_service.ensure_assignment(db, spec.device_id)
                    assignment.reconcile_status = "pending"
                    assignment.last_error_code = error_code[:64]
                    assignment.updated_at = config_service.utc_now()
                    db.add(assignment)
            db.commit()
        except Exception:  # pragma: no cover
            db.rollback()
            logger.exception("apply ack failed key=%s", spec.key)
            if spec.kind == "test" and spec.test_run_id:
                # DEF-006：ACK 落库失败（写锁/DB_BUSY）时登记终态，下一次 tick 重试落库，
                # 而不是让 test run 一直 running 直到超时兜底。
                self._pending_test_failures[spec.test_run_id] = (
                    "ack_persist_failed",
                    "控制消息 ACK 落库失败",
                )
        finally:
            db.close()

    def _apply_failure(self, spec: CommandSpec, code: str, message: str) -> None:
        db = self.session_factory()
        try:
            # C-01/C-02：同 _apply_ack —— 失败上报同样是写事务。
            begin_immediate(db)
            if spec.kind == "operation" and spec.operation_id:
                operation = db.get(Operation, spec.operation_id)
                if operation is not None and operation.status not in operation_service.TERMINAL_STATUSES:
                    operation_service.mark_unknown(db, operation, message)
                    self._attempts[operation.id] = self._attempts.get(operation.id, 0) + 1
                    if self._attempts[operation.id] >= int(self.settings.control_max_attempts):
                        operation_service.mark_reconcile_required(db, operation, message)
            elif spec.kind == "test" and spec.test_run_id:
                # Runtime 可能只是短暂断线：保持 queued，由 tick 重投；超过重试上限则超时
                run = db.get(TestRun, spec.test_run_id)
                if run is not None:
                    self._attempts[spec.test_run_id] = (
                        self._attempts.get(spec.test_run_id, 0) + 1
                    )
                    if self._attempts[spec.test_run_id] >= 3:
                        test_service.mark_timeout(db, run, f"{code}: {message}")
                    else:
                        run.status = "queued"
                        db.add(run)
            elif spec.kind == "config" and spec.version_id:
                assignment = config_service.ensure_assignment(db, spec.device_id)
                assignment.reconcile_status = "pending"
                assignment.last_error_code = code[:64]
                assignment.updated_at = config_service.utc_now()
                db.add(assignment)
            db.commit()
        except Exception:  # pragma: no cover
            db.rollback()
            logger.exception("apply failure failed key=%s", spec.key)
            if spec.kind == "test" and spec.test_run_id:
                self._pending_test_failures[spec.test_run_id] = (
                    "failure_persist_failed",
                    "测试失败结果落库失败",
                )
        finally:
            db.close()
