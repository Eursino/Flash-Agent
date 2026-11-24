"""TEST-004 预置测试用例库 + TEST-005 脱敏测试报告导出。

为什么单独一个模块：``jobs.py`` 是测试 Job 的生命周期路由（创建/详情/历史），本模块只
负责「用例库」与「报告导出」两个能力，避免和并行开发中的 Dry Run/对比执行抢同一个文件。

- ``GET /test-cases`` / ``GET /test-cases/{id}``：预置用例（含预填参数与断言清单）；
- ``GET /runtimes/{id}/tests/export``：导出该 Runtime 的测试报告（JSON / Markdown）；
- ``GET /tests/{id}/export``：导出单个 Job 的报告。

导出前**强制**脱敏自检（``test_report_service.assert_export_clean``）：密钥样式或原始
prompt 命中任何一条即拒绝导出（500 ``REPORT_REDACTION_FAILED``），并记失败审计。
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok
from console.api.schemas import DataEnvelope, TestOut
from console.db.models import Runtime, TestRun
from console.security.rbac import resolve_runtime_scope_chain
from console.services import test_case_service, test_report_service, test_service
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols import test_cases as cases_proto
from shared.protocols.roles import Permission

router = APIRouter(tags=["tests"])


class CaseRunCreate(BaseModel):
    """按预置用例发起测试的覆盖参数（等级由用例锁定，不允许传 level）。

    ``extra="forbid"``：传 ``level`` 之类的字段直接 400，避免「用例结论」与「等级」错配。
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["direct", "fast_tool", "complex"] | None = None
    prompt: str | None = Field(default=None, max_length=4000)
    tool_policy: Literal["mock_write_tools", "read_only"] | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=300)
    save_transcript: bool = False
    profile_id: str | None = Field(default=None, max_length=64)
    tools: list[dict[str, Any]] | None = Field(default=None, max_length=32)


# ---------------------------------------------------------------------------
# TEST-004 预置用例库
# ---------------------------------------------------------------------------
@router.get("/test-cases", response_model=DataEnvelope[dict],
            summary="预置测试用例库（TEST-004：含预填参数与断言清单）")
def list_test_cases(request: Request, principal: PrincipalDep):
    principal.require(Permission.TESTS_READ)
    items = cases_proto.list_cases()
    return ok(
        request,
        {
            "requirement": "TEST-004",
            "items": items,
            "count": len(items),
            # 用例是确定性夹具：工具默认本地 fixture（非真实 MCP 端点），如实声明。
            "scenario_note": "用例由 Runtime 内置确定性夹具执行（本地 SSE 脚本 + 本地只读工具），"
                             "不依赖外部模型/MCP 可用性；工具来源在 Job 结果 case.tool_source 中标明。",
        },
    )


@router.get("/test-cases/{case_id}", response_model=DataEnvelope[dict],
            summary="预置用例详情（参数预填 + 断言清单）")
def get_test_case(case_id: str, request: Request, principal: PrincipalDep):
    principal.require(Permission.TESTS_READ)
    case = cases_proto.get_case(case_id)
    if case is None:
        raise ApiError(
            404,
            "TEST_CASE_NOT_FOUND",
            "预置用例不存在",
            details={"available": [item["id"] for item in cases_proto.PRESET_CASES]},
        )
    return ok(request, cases_proto.case_public(case))


# ---------------------------------------------------------------------------
# TEST-004 按用例发起测试（参数预填）
# ---------------------------------------------------------------------------
def _idempotency(idempotency_key: str | None) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "写操作必须携带 Idempotency-Key")
    return idempotency_key.strip()[:128]


@router.post(
    "/runtimes/{runtime_id}/tests/cases/{case_id}",
    response_model=DataEnvelope[TestOut],
    status_code=202,
    summary="按预置用例发起测试（TEST-004：参数预填，需 Idempotency-Key）",
)
def run_test_case(
    runtime_id: str,
    case_id: str,
    payload: CaseRunCreate,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require(Permission.TESTS_WRITE)
    key = _idempotency(idempotency_key)
    _runtime(db, runtime_id)
    principal.require_scoped(Permission.TESTS_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    case = test_case_service.require_case(case_id)
    resolved = test_case_service.prefill(
        case, provided=set(payload.model_fields_set), payload=payload.model_dump()
    )
    level = resolved["level"]
    defaults = test_service.level_defaults(level)
    run, replayed = test_service.create_test_run(
        db,
        runtime_id=runtime_id,
        level=level,
        mode=resolved["mode"] or defaults["mode"],
        prompt=resolved["prompt"],
        tool_policy=resolved["tool_policy"],
        timeout_seconds=int(resolved["timeout_seconds"] or defaults["timeout_seconds"]),
        save_transcript=payload.save_transcript,
        idempotency_key=key,
        created_by=principal.user_id,
        tools=resolved["tools"] or [],
        profile_id=payload.profile_id,
    )
    if not replayed:
        # 用例快照固化进 request_json：之后用例库改版也不会改变历史 Job 的判据
        test_case_service.attach_case_request(db, run, case)
    if replayed:
        response.status_code = 200
    else:
        record_audit(
            db, action="test.case.run.create", target_type="test_run", target_id=run.id,
            outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            before=NO_PRIOR_VALUE,
            after={"runtime_id": runtime_id, "level": level, "case_id": case["id"],
                   "test_run_id": run.id},
            detail={"runtime_id": runtime_id, "level": level, "case_id": case["id"]},
        )
    return ok(request, test_service.serialize(run))


# ---------------------------------------------------------------------------
# TEST-005 脱敏报告导出
# ---------------------------------------------------------------------------
def _runtime(db, runtime_id: str) -> Runtime:  # noqa: ANN001
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    return runtime


def _select_runs(
    db,  # noqa: ANN001
    runtime_id: str,
    *,
    limit: int,
    case_id: str | None,
    level: str | None,
    status: str | None,
) -> list[TestRun]:
    query = db.query(TestRun).filter(TestRun.runtime_id == runtime_id)
    if level:
        query = query.filter(TestRun.level == level)
    if status:
        query = query.filter(TestRun.status == status)
    runs = query.order_by(TestRun.created_at.desc()).limit(limit * 5 if case_id else limit).all()
    if case_id:
        # case_id 存在 request_json 里（无独立列，避免为一张卡片加迁移）
        runs = [run for run in runs if _case_id_of(run) == case_id][:limit]
    return runs


def _case_id_of(run: TestRun) -> str | None:
    try:
        request = json.loads(run.request_json or "{}")
    except ValueError:
        return None
    return request.get("case_id") if isinstance(request, dict) else None


def _prompts(runs: list[TestRun]) -> list[str]:
    """导出前自检用：本次导出涉及 Job 的原始 prompt（只用于比对是否被回显）。"""
    prompts: list[str] = []
    for run in runs:
        try:
            request = json.loads(run.request_json or "{}")
        except ValueError:
            continue
        prompt = (request or {}).get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            prompts.append(prompt)
    return prompts


def _export(
    *,
    db,  # noqa: ANN001
    request: Request,
    principal,  # noqa: ANN001
    runtime: Runtime | None,
    runs: list[TestRun],
    format: Literal["json", "markdown"],
    baseline_test_id: str | None,
    scope: str,
    target_type: str,
    target_id: str,
) -> Response:
    if not runs:
        raise ApiError(404, "TEST_REPORT_EMPTY", "没有可导出的测试 Job")
    report = test_report_service.build_report(
        db,
        runtime=runtime,
        runs=runs,
        generated_by=principal.user_id,
        baseline_test_id=baseline_test_id,
        scope=scope,
    )
    body, media_type, filename = test_report_service.serialize_report(report, format=format)
    text = body.decode("utf-8")
    audit_common = {
        "actor_id": principal.user_id,
        "request_id": request_id(request) or None,
        "ip_address": client_ip(request) or None,
    }
    try:
        # 导出前强制自检：密钥样式 0 命中 + 原始 prompt 0 回显
        scan = test_report_service.assert_export_clean(text, _prompts(runs))
    except ApiError as exc:
        record_audit(
            db, action="test.report.export", target_type=target_type, target_id=target_id,
            outcome="failure",
            before={"exported": False},
            after={"exported": False, "format": format, "error": exc.code},
            detail={"format": format, "error": exc.code, **exc.details},
            **audit_common,
        )
        # 拒绝导出也要留痕：异常路径会回滚事务，这里显式提交审计再抛出。
        db.commit()
        raise
    record_audit(
        db, action="test.report.export", target_type=target_type, target_id=target_id,
        outcome="success",
        before={"exported": False},
        after={
            "format": format,
            "count": len(runs),
            "scope": scope,
            "baseline_source": (report.get("baseline") or {}).get("source"),
            "redaction_scan": scan,
        },
        **audit_common,
    )
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Redaction-Policy": test_report_service.REDACTION_POLICY_VERSION,
            "X-Redaction-Scan": "passed",
        },
    )


@router.get("/runtimes/{runtime_id}/tests/export",
            summary="导出该 Runtime 的脱敏测试报告（JSON/Markdown，TEST-005）")
def export_runtime_tests(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    format: Literal["json", "markdown"] = Query("json"),
    limit: int = Query(20, ge=1, le=200),
    case_id: str | None = Query(None, max_length=64),
    level: str | None = Query(None, max_length=32),
    status: str | None = Query(None, max_length=16),
    baseline_test_id: str | None = Query(None, max_length=64),
):
    principal.require(Permission.TESTS_READ)
    runtime = _runtime(db, runtime_id)
    principal.require_scoped(Permission.TESTS_READ, resolve_runtime_scope_chain(db, runtime_id))
    runs = _select_runs(
        db, runtime_id, limit=limit, case_id=case_id, level=level, status=status
    )
    return _export(
        db=db,
        request=request,
        principal=principal,
        runtime=runtime,
        runs=runs,
        format=format,
        baseline_test_id=baseline_test_id,
        scope="runtime",
        target_type="runtime",
        target_id=runtime_id,
    )


@router.get("/tests/{test_id}/export", summary="导出单个测试 Job 的脱敏报告（TEST-005）")
def export_test_run(
    test_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    format: Literal["json", "markdown"] = Query("json"),
    baseline_test_id: str | None = Query(None, max_length=64),
):
    principal.require(Permission.TESTS_READ)
    run = db.get(TestRun, test_id)
    if run is None:
        raise ApiError(404, "TEST_RUN_NOT_FOUND", "测试任务不存在")
    principal.require_scoped(Permission.TESTS_READ, resolve_runtime_scope_chain(db, run.runtime_id))
    return _export(
        db=db,
        request=request,
        principal=principal,
        runtime=db.get(Runtime, run.runtime_id),
        runs=[run],
        format=format,
        baseline_test_id=baseline_test_id,
        scope="run",
        target_type="test_run",
        target_id=run.id,
    )
