"""治理路由：Drift / Upgrade Readiness / 指标保留 / 审计导出（B-07 / CFG-010 / RT-008）。"""

from __future__ import annotations

import csv
import io
import json

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    DataEnvelope,
    DriftCorrectionRequest,
    MetricsPurgeRequest,
)
from console.db.models import Runtime
from console.services import drift_service, readiness_service, telemetry_service
from console.services.audit_service import export_events_masked, record_audit
from shared.protocols.roles import Permission

router = APIRouter(tags=["governance"])


@router.get("/config-drift", response_model=DataEnvelope[dict], summary="配置 Drift 列表")
def config_drift(
    request: Request, db: DbSession, principal: PrincipalDep,
    include_in_sync: bool = Query(False),
):
    principal.require(Permission.CONFIGS_READ)
    return ok(request, drift_service.scan(db, include_in_sync=include_in_sync))


@router.post("/runtimes/{runtime_id}/config:correct", response_model=DataEnvelope[dict],
             summary="人工校正 Drift（reapply / accept_applied / rollback）")
def correct_drift(runtime_id: str, payload: DriftCorrectionRequest, request: Request,
                  db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.CONFIGS_PUBLISH)
    if db.get(Runtime, runtime_id) is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    result = drift_service.correct(
        db, runtime_id, action=payload.action, target_version_id=payload.target_version_id
    )
    record_audit(
        db, action=f"config.drift.correct.{payload.action}", target_type="runtime",
        target_id=runtime_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before=result["before"], after=result["after"],
    )
    return ok(request, result)


@router.get("/runtimes/{runtime_id}/upgrade-readiness", response_model=DataEnvelope[dict],
            summary="Upgrade Readiness（能力/版本/配置兼容性）")
def upgrade_readiness(runtime_id: str, request: Request, db: DbSession,
                      principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    return ok(request, readiness_service.evaluate(db, runtime_id))


@router.get("/maintenance/metrics", response_model=DataEnvelope[dict], summary="指标存储统计")
def metrics_stats(request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.METRICS_READ)
    settings = request.app.state.settings
    stats = telemetry_service.retention_stats(db)
    stats["retention_days"] = settings.metrics_retention_days
    return ok(request, stats)


@router.post("/maintenance/metrics:purge", response_model=DataEnvelope[dict],
             summary="按保留策略清理指标（默认 30 天）")
def purge_metrics(payload: MetricsPurgeRequest, request: Request, db: DbSession,
                  principal: PrincipalDep):
    principal.require_global(Permission.BACKUPS_WRITE)
    result = telemetry_service.purge_expired(db, retention_days=payload.retention_days)
    record_audit(
        db, action="metrics.purge", target_type="metric_sample", target_id="all",
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after=result,
    )
    return ok(request, result)


@router.get("/audit-events/export", summary="审计导出（脱敏 + 哈希链；JSON/CSV）")
def export_audit_events(
    request: Request, db: DbSession, principal: PrincipalDep,
    action: str | None = Query(None, max_length=64),
    outcome: str | None = Query(None, max_length=16),
    limit: int = Query(5000, ge=1, le=20000),
    format: str = Query("json", pattern="^(json|csv)$"),
):  # noqa: ANN201
    principal.require(Permission.AUDIT_READ)
    items = export_events_masked(db, action=action, outcome=outcome, limit=limit)
    record_audit(
        db, action="audit.export", target_type="audit_event", target_id="all",
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"count": len(items), "format": format},
    )
    if format == "csv":
        buffer = io.StringIO()
        columns = [
            "id", "created_at", "actor_id", "actor_type", "action", "target_type",
            "target_id", "outcome", "request_id", "ip_address", "detail", "chain_hash",
        ]
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            row = dict(item)
            row["detail"] = json.dumps(row.get("detail") or {}, ensure_ascii=False)
            writer.writerow(row)
        return Response(
            content=buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="audit-export.csv"'},
        )
    return ok(request, {
        "items": items,
        "count": len(items),
        "masked": True,
        "chain_version": "sha256_v1",
    })


@router.get("/audit-events/export.csv", include_in_schema=False)
def export_audit_csv_alias(request: Request, db: DbSession, principal: PrincipalDep):
    return export_audit_events(request, db, principal, None, None, 5000, "csv")
