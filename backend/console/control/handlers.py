"""Console 侧控制消息处理器（同步，运行在 `asyncio.to_thread` 中）。

每个处理器都只写 SQLite 并以数据库为准（需求 §7.6）；返回给设备的 ACK/NACK
载荷携带幂等所需的结果（例如 CONFIG_FETCH 的完整配置体）。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import ConfigVersion, Operation, Runtime, TestRun
from console.services import (
    config_service,
    node_telemetry_service,
    operation_service,
    provisioning_fallback,
    revocation_guard,
    runtime_service,
    secret_injection,
    telemetry_service,
    test_case_service,
    test_service,
    tool_audit_service,
)
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols import provisioning as provisioning_protocol
from shared.protocols.envelope import (
    Envelope,
    EnvelopeError,
    EnvelopeType,
    ErrorCode,
    build_ack,
    make_envelope,
    rfc3339,
    utc_now,
)
from shared.protocols.tool_audit import MAX_EVENTS_PER_BATCH

logger = logging.getLogger("flashagent.console.control.handlers")

PROTOCOL_HEARTBEAT_COMPONENTS = ("provider", "mcp", "channels", "runner")

#: 会申报 ``last_good_version_id`` 的入站消息（MINOR-04 预检结果只在两者间传递）。
_LAST_GOOD_MESSAGE_TYPES = frozenset({EnvelopeType.HELLO, EnvelopeType.HEARTBEAT})


def handle_inbound(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any,
    last_good_probe: config_service.LastGoodProbe | None = None,
) -> Envelope:
    handler = _HANDLERS.get(envelope.type)
    if handler is None:
        return _nack(
            envelope,
            ErrorCode.UNSUPPORTED_TYPE,
            f"控制面不接受 {envelope.type.value}",
            device_type=device_type,
            device_id=device_id,
        )
    extra: dict[str, Any] = {}
    if last_good_probe is not None and envelope.type in _LAST_GOOD_MESSAGE_TYPES:
        # MINOR-04：把写闸之外算好的 last_good 预检结果带进处理器，避免写事务内探测。
        extra["last_good_probe"] = last_good_probe
    try:
        return handler(
            db, device_type=device_type, device_id=device_id, envelope=envelope,
            settings=settings, **extra,
        )
    except EnvelopeError as exc:
        return _nack(envelope, exc.code, exc.message, device_type=device_type, device_id=device_id)
    except ApiError as exc:
        return _nack(
            envelope, exc.code, exc.message, device_type=device_type, device_id=device_id,
            status=exc.status_code,
        )
    except Exception:  # pragma: no cover - 兜底
        logger.exception("handler %s failed", envelope.type.value)
        return _nack(
            envelope, ErrorCode.INTERNAL_ERROR, "控制面处理消息失败",
            device_type=device_type, device_id=device_id,
        )


# ---------------------------------------------------------------------------
# HELLO / WELCOME
# ---------------------------------------------------------------------------


def _handle_hello(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any,
    last_good_probe: config_service.LastGoodProbe | None = None,
) -> Envelope:
    payload = envelope.payload
    claimed = payload.get("device_id")
    if claimed and str(claimed) != device_id:
        raise ApiError(401, "DEVICE_MISMATCH", "HELLO 声明的设备身份与凭证不一致")
    protocol = str(payload.get("protocol_version") or envelope.protocol_version)
    capabilities = [str(item)[:64] for item in (payload.get("capabilities") or [])][:32]
    version = str(payload.get("version") or "")[:64]
    now = rfc3339(utc_now())

    if device_type == "runtime":
        # BE7：HELLO 也是写 ``status`` 的入口 —— 条件 UPDATE 触锁 + 终态闸，注销与在途
        # HELLO 交错时同样不可能把 ``revoked`` 写回 online（与心跳/回执同口径）。
        runtime = revocation_guard.guard_runtime_write(db, device_id)
        prior_status = runtime.status
        prior_version = runtime.runtime_version
        # status 本体用条件 UPDATE 落库（``SET status='online' WHERE id=? AND status<>'revoked'``），
        # 仍在上面取得的 R 行写锁内 ⇒ rowcount 必为 1，且绝不覆盖已提交的 revoked。
        revocation_guard.guard_runtime_status(db, device_id, status="online", now=now)
        runtime.protocol_version = protocol[:32]
        runtime.runtime_version = version
        runtime.capabilities_json = json.dumps(capabilities, ensure_ascii=False)
        runtime.last_seen_at = now
        runtime.updated_at = now
        if payload.get("applied_version_id"):
            runtime.applied_version_id = str(payload["applied_version_id"])[:64]
        if payload.get("last_good_version_id"):
            # M-06：设备申报的 last_good 必须存在且已发布，Console 不盲信。
            config_service.promote_last_good(
                db, device_id, str(payload["last_good_version_id"])[:64],
                reported_by_device=True, probe=last_good_probe,
            )
        if payload.get("effective_config_sha256"):
            runtime.effective_config_sha256 = str(payload["effective_config_sha256"])[:128]
        db.add(runtime)
        assignment = config_service.ensure_assignment(db, device_id)
        assignment.updated_at = now
        db.add(assignment)
        db.flush()
        config_service.ensure_runtime_desired(db, device_id)
        manifest = config_service.desired_manifest(db, device_id)
        record_audit(
            db, action="runtime.control.hello", target_type="runtime", target_id=device_id,
            outcome="success", actor_type="runtime",
            # SEC-005：上线握手 = 旧状态/旧版本 → online + 新版本（能力清单随快照留痕）。
            before={"status": prior_status, "runtime_version": prior_version},
            after={"status": runtime.status, "runtime_version": version,
                   "protocol_version": protocol, "capabilities": capabilities,
                   "applied_version_id": runtime.applied_version_id},
            detail={"version": version, "capabilities": capabilities,
                    "applied_version_id": runtime.applied_version_id},
        )
    else:
        from console.db.models import Node

        # BE7：Node HELLO 同口径（条件 UPDATE 触锁 + ``NODE_REVOKED`` 终态闸）。
        node = revocation_guard.guard_node_write(db, device_id)
        node_prior_status = node.status
        node_prior_version = node.version
        # status 本体用条件 UPDATE 落库（仍在上面取得的 N 行写锁内）。
        revocation_guard.guard_node_status(db, device_id, status="online", now=now)
        node.protocol_version = protocol[:32]
        node.version = version
        node.capabilities_json = json.dumps(capabilities, ensure_ascii=False)
        # v1.2 OBS N1：HELLO 同样携带 docker_tls 摘要（重连后立即刷新，不必等首个心跳）
        tls_summary = node_telemetry_service.store_docker_tls(node, payload.get("docker_tls"))
        node.last_seen_at = now
        node.updated_at = now
        db.add(node)
        db.flush()
        manifest = None
        record_audit(
            db, action="node.control.hello", target_type="node", target_id=device_id,
            outcome="success", actor_type="node",
            before={"status": node_prior_status, "version": node_prior_version},
            after={"status": node.status, "version": node.version,
                   "protocol_version": node.protocol_version,
                   "docker_tls_state": (tls_summary or {}).get("state")},
            detail={"version": version, "capabilities": capabilities,
                    "docker_tls_state": (tls_summary or {}).get("state")},
        )

    welcome = make_envelope(
        EnvelopeType.WELCOME,
        payload={
            "protocol_version": envelope.protocol_version,
            "server_time": now,
            "device_type": device_type,
            "device_id": device_id,
            "heartbeat_interval_seconds": settings.control_heartbeat_interval_seconds,
            "offline_threshold_seconds": settings.control_offline_threshold_seconds,
            "command_ttl_seconds": settings.control_command_ttl_seconds,
            "desired": manifest,
            "capabilities": capabilities,
        },
        node_id=device_id if device_type == "node" else envelope.node_id,
        runtime_id=device_id if device_type == "runtime" else envelope.runtime_id,
        correlation_id=envelope.correlation_id,
        ttl_seconds=None,
    )
    return welcome


# ---------------------------------------------------------------------------
# HEARTBEAT
# ---------------------------------------------------------------------------


def _handle_heartbeat(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any,
    last_good_probe: config_service.LastGoodProbe | None = None,
) -> Envelope:
    result = runtime_service.record_heartbeat(
        db, device_type=device_type, device_id=device_id, payload=envelope.payload,
        last_good_probe=last_good_probe,
    )
    desired = (
        config_service.desired_manifest(db, device_id) if device_type == "runtime" else None
    )
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={
            "server_time": rfc3339(utc_now()),
            "reconcile_status": result.reconcile_status,
            "applied_version_id": result.applied_version_id,
            "desired_version_id": result.desired_version_id,
            "desired": desired,
        },
    )


# ---------------------------------------------------------------------------
# 配置双阶段
# ---------------------------------------------------------------------------


def _runtime_or_error(db: Session, device_id: str) -> Runtime:
    runtime = db.get(Runtime, device_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    return runtime


def _handle_config_fetch(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    if device_type != "runtime":
        raise ApiError(400, "NOT_APPLICABLE", "CONFIG_FETCH 只适用于 Runtime")
    runtime = _runtime_or_error(db, device_id)
    requested = str(envelope.payload.get("version_id") or runtime.desired_version_id or "")
    if not requested:
        raise ApiError(409, "NO_DESIRED_VERSION", "没有待下发的配置版本")
    version = db.get(ConfigVersion, requested)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "只能取已发布版本")
    if runtime.desired_version_id and requested != runtime.desired_version_id:
        raise ApiError(409, "VERSION_NOT_DESIRED", "请求的版本不是该 Runtime 的期望版本")
    outcome = config_service.validate_effective_config(db, device_id)
    if not outcome.valid:
        raise ApiError(
            409, "CONFIG_INVALID", "合并后的有效配置未通过 Schema 校验: "
            + "; ".join(outcome.errors[:5])
        )
    manifest = config_service.desired_manifest(db, device_id) or {}
    effective = config_service.effective_config(db, device_id)
    # MAJOR-M2：SecretRef 解析结果随下发一次交付（引用名 → 明文，独立字段，不进 body）。
    # 配置体/版本快照/导出永远只有引用；Runtime 落 0600 状态文件后按引用取用。
    # v1.3.1 方案乙：Channel ``bot_secret_ref`` 与 Provider ``api_key_ref`` 同一份 map。
    injected_secrets = secret_injection.runtime_secret_values(db, effective)
    # SEC-005 同口径：解析动作写审计，只记引用名/来源（明文永不落审计）。
    for ref in sorted(injected_secrets):
        secret = secret_injection.find_secret_by_ref(db, ref)
        record_audit(
            db,
            action="secret.inject",
            target_type="secret",
            target_id=secret.id if secret is not None else ref,
            outcome="success",
            actor_type="runtime",
            runtime_id=runtime.id,
            before=NO_PRIOR_VALUE,
            after={"ref": ref, "source": "config_fetch", "runtime_id": runtime.id},
            detail={
                "ref": ref,
                "source": "config_fetch",
                "key_version": secret.key_version if secret is not None else "",
            },
        )
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={
            "version_id": version.id,
            "version_no": version.version_no,
            "sha256": config_service.body_sha256(effective),
            "version_sha256": version.body_sha256,
            "schema_version": version.schema_version,
            "change_class": manifest.get("change_class", "component_restart"),
            "changed_paths": manifest.get("changed_paths", []),
            "body": effective,
            "secrets": injected_secrets,
            "fetched_at": rfc3339(utc_now()),
        },
    )


def _handle_config_prepared(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    version_id = _require_version_id(envelope)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    manifest = config_service.desired_manifest(db, device_id) or {}
    reported_class = str(envelope.payload.get("change_class") or "")
    if reported_class and reported_class != manifest.get("change_class"):
        raise ApiError(
            409,
            "CHANGE_CLASS_MISMATCH",
            f"设备上报变更等级 {reported_class} 与服务端判定 {manifest.get('change_class')} 不一致",
        )
    config_service.mark_applying(db, device_id, version_id)
    record_audit(
        db, action="config.apply.prepared", target_type="config_version", target_id=version_id,
        outcome="success", actor_type="runtime",
        # SEC-005：双阶段第一阶段 = 已下发 → 已准备（落盘前后态）。
        before={"stage": "requested"},
        after={"stage": "prepared", "version_id": version_id,
               "change_class": manifest.get("change_class")},
        detail={"runtime_id": device_id},
    )
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={"version_id": version_id, "stage": "prepared"},
    )


def _handle_config_applied(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    version_id = _require_version_id(envelope)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    sha256 = str(envelope.payload.get("sha256") or "")
    effective_body = config_service.effective_config(db, device_id)
    expected = config_service.body_sha256(effective_body)
    if not sha256 or sha256 != expected:
        raise ApiError(409, "CONFIG_HASH_MISMATCH", "设备应用的配置哈希与有效配置不一致")
    config_service.mark_applied(
        db, device_id, version_id, sha256=sha256, applied_body_value=effective_body
    )
    operation_service.finish_config_operation(
        db, device_id, version_id, ok=True, message="Runtime 上报 CONFIG_APPLIED"
    )
    record_audit(
        db, action="config.apply.applied", target_type="config_version", target_id=version_id,
        outcome="success", actor_type="runtime",
        before={"stage": "prepared"},
        after={"stage": "applied", "version_id": version_id, "sha256": sha256},
        detail={"runtime_id": device_id, "sha256": sha256},
    )
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={"version_id": version_id, "applied_version_id": version_id},
    )


def _handle_config_failed(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    version_id = _require_version_id(envelope)
    error_code = str(envelope.payload.get("error_code") or "CONFIG_APPLY_FAILED")[:64]
    message = str(envelope.payload.get("message") or "")[:500]
    config_service.mark_failed(db, device_id, version_id, error_code=error_code, message=message)
    operation_service.finish_config_operation(
        db, device_id, version_id, ok=False, error_code=error_code, message=message
    )
    record_audit(
        db, action="config.apply.failed", target_type="config_version", target_id=version_id,
        outcome="failure", actor_type="runtime",
        before={"stage": "prepared"},
        after={"stage": "failed", "version_id": version_id, "error_code": error_code},
        detail={"runtime_id": device_id, "error_code": error_code, "message": message},
    )
    # MAJOR-1（AUD-005 审查 R1）：重试上限 —— 同一期望版本已失败到上限就停止自动重推，
    # 落明确失败态（last_error_code=APPLY_RETRY_EXHAUSTED(...)）+ 审计告警。
    # 控制面（plane._collect_config_pushes）据此不再逐 tick 重推同一版本。
    assignment = config_service.ensure_assignment(db, device_id)
    attempts = config_service.apply_attempts_for(assignment, version_id)
    max_attempts = config_service.apply_retry_max_attempts(settings)
    if attempts >= max_attempts:
        config_service.mark_apply_retry_exhausted(
            db, device_id, version_id,
            error_code=error_code, attempts=attempts, max_attempts=max_attempts,
        )
        logger.error(
            "配置应用重试耗尽，停止自动重推 runtime=%s version=%s attempts=%s error=%s",
            device_id, version_id, attempts, error_code,
        )
        record_audit(
            db, action="config.apply.retry_exhausted", target_type="config_version",
            target_id=version_id, outcome="failure", actor_type="runtime",
            before={"stage": "failed", "attempts": attempts - 1},
            after={"stage": "failed", "attempts": attempts, "exhausted": True},
            detail={
                "runtime_id": device_id, "error_code": error_code,
                "attempts": attempts, "max_attempts": max_attempts,
                "note": "已达自动重试上限，需人工修复配置后发布新版本（新版本重置计数）",
            },
        )
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={
            "version_id": version_id, "error_code": error_code,
            "attempts": attempts,
            "max_attempts": max_attempts,
            "retry_exhausted": attempts >= max_attempts,
        },
    )


# ---------------------------------------------------------------------------
# Operation 进度
# ---------------------------------------------------------------------------


def _progress_rejection(
    operation: Operation, status: str, message: str, payload: dict[str, Any]
) -> tuple[str | None, str, dict[str, Any] | None]:
    """Node 进度路径上的失败收敛（v1.2 F1 W2-7 + W4-FIX P2-1/P3-3）。

    两条子路径：

    1. **旧 Node 降级**：pre-W2 Node 会在 ``_precheck`` 直接 NACK（走
       ``plane._apply_ack``）；再老一点的实现可能先 ACK 再回一条 ``status=failed`` 的
       ``OPERATION_PROGRESS``（消息里带 ``COMMAND_REJECTED: 动作不在白名单``）。这里做
       同一套映射，并补上人工回退出口，避免前端只看到 ``COMMAND_REJECTED``。
    2. **其它失败**（W4-FIX）：provision/deprovision 的真实失败（镜像 pull 失败、
       健康检查超时、卷初始化失败……）同样是终态 —— 保留节点原始码并给出结构化
       ``manual_fallback``，让失败页能自助恢复（设计 §4.7/§5.1）。
    """
    if status not in {"failed", "error"}:
        return None, message, None
    explicit = payload.get("error_code")
    operation_type = operation.operation_type or "provision"
    mapped = provisioning_protocol.classify_rejection(
        operation_type=operation_type,
        error_code=explicit,
        message=message,
    )
    if mapped is not None:
        text = provisioning_protocol.rejection_message(
            operation_type=operation_type,
            error_code=mapped,
            detail=message,
            runtime_id=operation.runtime_id,
        )
        fallback = provisioning_protocol.manual_fallback(
            operation_type=operation_type,
            runtime_id=operation.runtime_id,
            error_code=mapped,
            detail=message,
        )
        return mapped, text, fallback
    if operation_type not in provisioning_protocol.CONTAINER_OPERATION_TYPES:
        return None, message, None
    # 进度路径的 error_code 常被 Node 塞进 ``details.error_code``（``_fail`` 的 details），
    # payload 顶层不一定有；两处都认，避免把可修复失败退化成「未知」。
    details = payload.get("details")
    if explicit is None and isinstance(details, dict):
        explicit = details.get("error_code")
    code, text, fallback = provisioning_fallback.node_failure(operation, explicit, message)
    return code, text, fallback


def _handle_operation_progress(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    payload = envelope.payload
    operation_id = str(payload.get("operation_id") or envelope.correlation_id or "")
    if not operation_id:
        raise ApiError(400, "INVALID_PAYLOAD", "OPERATION_PROGRESS 缺少 operation_id")
    operation = db.get(Operation, operation_id)
    if operation is None:
        raise ApiError(404, "OPERATION_NOT_FOUND", "操作不存在")
    if operation.node_id and device_type == "node" and operation.node_id != device_id:
        raise ApiError(403, "FORBIDDEN", "Node 不属于该操作")
    # M-04：runtime 设备同样必须校验归属 —— 否则任何一台 Runtime 都能改写别的
    # Runtime 的 restart/upgrade 进度与终态（record_progress 允许 succeeded/failed）。
    if device_type == "runtime":
        if operation.runtime_id != device_id:
            raise ApiError(403, "FORBIDDEN", "Runtime 不属于该操作")
    raw_status = str(payload.get("status") or "running")
    raw_message = str(payload.get("message") or "")
    rejection_code, progress_message, fallback = _progress_rejection(
        operation, raw_status, raw_message, payload
    )
    operation_service.record_progress(
        db,
        operation,
        phase=str(payload.get("phase") or "unknown"),
        status=raw_status,
        message=progress_message,
        error_code=rejection_code,
    )
    details = payload.get("details")
    merged: dict[str, Any] = dict(details) if isinstance(details, dict) else {}
    if fallback is not None:
        # v1.2 W4-FIX P2-1：失败终态必须落结构化人工出口；与 Node 自带的 details
        # 合并（不覆盖 Node 的容器名/阶段等对账信息），且不改写 Node 给的同名键。
        merged.setdefault("manual_fallback", fallback)
    if merged:
        # C-04：保留 upgrade/recreate/rollback 的卷与镜像信息（不含任何凭据）
        operation_service.record_result(db, operation, merged)
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={"operation_id": operation.id, "status": operation.status,
                "phase": operation.phase},
    )


# ---------------------------------------------------------------------------
# 测试 Job
# ---------------------------------------------------------------------------


def _handle_test_progress(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    run_id = str(envelope.payload.get("test_run_id") or envelope.correlation_id or "")
    run = db.get(TestRun, run_id) if run_id else None
    if run is None:
        raise ApiError(404, "TEST_RUN_NOT_FOUND", "测试任务不存在")
    if run.runtime_id != device_id:
        raise ApiError(403, "FORBIDDEN", "测试任务不属于该 Runtime")
    test_service.apply_progress(db, run, envelope.payload)
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={"test_run_id": run.id, "status": run.status},
    )


def _handle_test_result(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    run_id = str(envelope.payload.get("test_run_id") or envelope.correlation_id or "")
    run = db.get(TestRun, run_id) if run_id else None
    if run is None:
        raise ApiError(404, "TEST_RUN_NOT_FOUND", "测试任务不存在")
    if run.runtime_id != device_id:
        raise ApiError(403, "FORBIDDEN", "测试任务不属于该 Runtime")
    prior_status = run.status
    test_service.apply_result(db, run, envelope.payload)
    # TEST-004：用例断言明细写进 result_json.case（非用例 Job 自动跳过）
    test_case_service.attach_case_result(db, run, envelope.payload)
    record_audit(
        db, action="test.run.finish", target_type="test_run", target_id=run.id,
        outcome="success" if run.status == "succeeded" else "failure", actor_type="runtime",
        # SEC-005：测试收尾 = 运行中 → 终态（含真实计数）。
        before={"status": prior_status},
        after={"status": run.status, "level": run.level},
        detail={"level": run.level, "status": run.status, "metrics": json.loads(run.metrics_json)},
    )
    return _ack(
        envelope, device_type=device_type, device_id=device_id,
        result={"test_run_id": run.id, "status": run.status},
    )


# ---------------------------------------------------------------------------
# 遥测
# ---------------------------------------------------------------------------


def _handle_metrics_batch(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    if device_type != "runtime":
        raise ApiError(400, "NOT_APPLICABLE", "METRICS_BATCH 只适用于 Runtime")
    samples = envelope.payload.get("samples") or []
    if not isinstance(samples, list):
        raise ApiError(400, "INVALID_PAYLOAD", "samples 必须是数组")
    result = telemetry_service.ingest_batch(
        db,
        runtime_id=device_id,
        samples=samples,
        bucket_seconds=settings.metrics_bucket_seconds,
    )
    return _ack(envelope, device_type=device_type, device_id=device_id, result=result)


# ---------------------------------------------------------------------------
# 工具审计（v1.2 F2 W1-4 / D6）
# ---------------------------------------------------------------------------


def _handle_tool_audit(
    db: Session, *, device_type: str, device_id: str, envelope: Envelope, settings: Any
) -> Envelope:
    """``TOOL_AUDIT`` → ``fa_audit_events``（action=``tool.http_request``）。

    整批结构问题（非 Runtime / 非数组 / 超过 32 条）NACK；单条事件非法只跳过并计数
    （见 ``tool_audit_service.ingest_batch``）。
    """
    if device_type != "runtime":
        raise ApiError(400, "NOT_APPLICABLE", "TOOL_AUDIT 只适用于 Runtime")
    events = envelope.payload.get("events")
    if not isinstance(events, list):
        raise ApiError(400, "INVALID_PAYLOAD", "events 必须是数组")
    if len(events) > MAX_EVENTS_PER_BATCH:
        raise ApiError(
            400,
            "INVALID_PAYLOAD",
            f"单批事件不得超过 {MAX_EVENTS_PER_BATCH} 条（收到 {len(events)}）",
        )
    result = tool_audit_service.ingest_batch(db, runtime_id=device_id, events=events)
    return _ack(envelope, device_type=device_type, device_id=device_id, result=result)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
_HANDLERS = {
    EnvelopeType.HELLO: _handle_hello,
    EnvelopeType.HEARTBEAT: _handle_heartbeat,
    EnvelopeType.CONFIG_FETCH: _handle_config_fetch,
    EnvelopeType.CONFIG_PREPARED: _handle_config_prepared,
    EnvelopeType.CONFIG_APPLIED: _handle_config_applied,
    EnvelopeType.CONFIG_FAILED: _handle_config_failed,
    EnvelopeType.OPERATION_PROGRESS: _handle_operation_progress,
    EnvelopeType.TEST_PROGRESS: _handle_test_progress,
    EnvelopeType.TEST_RESULT: _handle_test_result,
    EnvelopeType.METRICS_BATCH: _handle_metrics_batch,
    EnvelopeType.TOOL_AUDIT: _handle_tool_audit,
}


def _require_version_id(envelope: Envelope) -> str:
    version_id = str(envelope.payload.get("version_id") or "")
    if not version_id:
        raise ApiError(400, "INVALID_PAYLOAD", "缺少 version_id")
    return version_id


def _ack(
    envelope: Envelope,
    *,
    device_type: str,
    device_id: str,
    result: dict[str, Any] | None = None,
) -> Envelope:
    return build_ack(
        acked_message_id=envelope.message_id,
        ok=True,
        result=result,
        node_id=device_id if device_type == "node" else envelope.node_id,
        runtime_id=device_id if device_type == "runtime" else envelope.runtime_id,
        correlation_id=envelope.correlation_id,
    )


def _nack(
    envelope: Envelope,
    code: ErrorCode | str,
    message: str,
    *,
    device_type: str,
    device_id: str,
    status: int | None = None,
) -> Envelope:
    payload_extra: dict[str, Any] = {}
    if status is not None:
        payload_extra["http_status"] = status
    ack = build_ack(
        acked_message_id=envelope.message_id,
        ok=False,
        error_code=code,
        message=message,
        node_id=device_id if device_type == "node" else envelope.node_id,
        runtime_id=device_id if device_type == "runtime" else envelope.runtime_id,
        correlation_id=envelope.correlation_id,
    )
    if payload_extra:
        ack = ack.model_copy(update={"payload": {**ack.payload, **payload_extra}})
    return ack
