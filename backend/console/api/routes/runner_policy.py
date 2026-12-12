"""UI-12 Runner 策略 API 族（M-09 缺口补齐）。

人类实测时 Runner 策略页显示「后端能力未就绪（M-09）」。UI-12 是**已确认需求**
（模式 / 预算 / 工具批次 / 超时，选择策略 / 测试 / 发布，不允许无预算循环），本路由
补齐它需要的四个端点。

设计约束（lead 定）：**单一事实源=配置管线**。runner 策略就是配置 ``body["runner"]``
段，已经由 ``config_service`` 三级继承下发生效（J1 已验证）。这里的四个端点只是面向
UI-12 的**便捷门面**，底层一律复用 ``config_service`` 与 ``test_service``，不新建任何
平行配置体系：

===================================  ===============================================
``GET  /api/v1/runner-policy``       生效 runner 策略（effective 提取）+ 全局默认 +
                                     字段来源（三层继承可视化）+ 建议预设 + 校验边界
``PUT  /api/v1/runner-policy``       把策略写进 runtime 作用域配置**草稿**
                                     （其余段继承当前生效），``configs:write`` +
                                     CSRF + 审计
``POST /api/v1/runner-policy/publish``  复用既有 validate + publish 管线，
                                     ``configs:publish`` + 作用域 + 审计
``POST /api/v1/runner-policy/test``  复用测试中心隔离会话（L4 式）跑**候选**策略，
                                     ``tests:write`` + 作用域 + 审计
===================================  ===============================================
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Header, Query, Request, Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok
from console.api.schemas import (
    ConfigVersionOut,
    DataEnvelope,
    RunnerPolicyDraftOut,
    RunnerPolicyOut,
    RunnerPolicyPublishOut,
    RunnerPolicyPublishRequest,
    RunnerPolicyTestOut,
    RunnerPolicyTestRequest,
    RunnerPolicyUpdate,
    TestOut,
)
from console.db.models import ConfigTemplate, ConfigVersion, Runtime
from console.security.rbac import resolve_runtime_scope_chain
from console.services import config_service, runner_policy_service, test_service
from console.services.audit_service import record_audit, record_failure_audit_committed
from shared.protocols.roles import Permission

router = APIRouter(tags=["config"])

#: 测试中心 L4（真实 flash 内核跑一轮）的等级；UI-12「测试」按钮即走这里。
TEST_LEVEL_AGENT = "agent_e2e"

#: 测试 Job 的 timeout 上限（与 ``TestCreate.timeout_seconds`` 的 300s 对齐）；
#: 策略本身的 ``timeout_seconds`` 可以更大（配置上限 600），测试时如实回报实际值。
TEST_TIMEOUT_CAP_SECONDS = 300


def _load_runtime(db, runtime_id: str) -> Runtime:  # noqa: ANN001
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    return runtime


def _require_idempotency(idempotency_key: str | None) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "写操作必须携带 Idempotency-Key")
    return idempotency_key.strip()[:128]


@router.get("/runner-policy", response_model=DataEnvelope[RunnerPolicyOut],
            summary="生效 Runner 策略（UI-12）")
def get_runner_policy(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    runtime_id: str = Query(..., min_length=1, max_length=64),
):
    """返回该 Runtime **当前生效**的 runner 策略，以及对照信息。

    * ``effective``：三级继承合并后的 5 个策略字段（UI 只读展示的权威值）；
    * ``global_default``：公司默认层（``scope_type=global``）的 runner 段 ——
      UI 需要区分「全局默认」与「Runtime 覆盖」（需求 §6.3 ``config source``）；
    * ``sources`` / ``overrides``：逐字段的来源层（global / runtime_group / runtime），
      没有任何覆盖时字段来源就是全局默认；
    * ``limits``：§6.4 取值范围 + 组织上限 + 各模式**硬上限**（运行期会夹到这些值，
      UI 据此把表单上限与后端对齐）；
    * ``presets``：§4.2 建议起始策略（按字段覆盖，不覆盖未列出的字段）；
    * ``draft_version`` / ``published_version``：UI-12 自己的策略模板版本状态。

    只读：不写任何行（策略模板不存在时返回 ``null``，不做懒创建 —— 草稿由 PUT 产生）。
    """
    principal.require(Permission.CONFIGS_READ)
    _load_runtime(db, runtime_id)
    principal.require_scoped(
        Permission.CONFIGS_READ, resolve_runtime_scope_chain(db, runtime_id)
    )
    return ok(request, runner_policy_service.policy_view(db, runtime_id))


@router.put("/runner-policy", response_model=DataEnvelope[RunnerPolicyDraftOut],
            summary="保存 Runner 策略草稿（UI-12）")
def put_runner_policy(
    payload: RunnerPolicyUpdate, request: Request, db: DbSession, principal: PrincipalDep
):
    """把 UI-12 表单写进**该 Runtime 作用域的配置草稿版本**（不直接下发）。

    * 字段部分更新：只提交要改的字段，其余保持当前生效值；
    * 草稿体 = 当前生效配置（去掉运行期资源段 ``channels``）+ 合并后的 ``runner``
      段 —— 「其余段继承当前生效」，发布后不会把 provider/tools 清空；
    * 校验（与运行期同一份 ``shared.protocols.runner_policy``）：
      ``mode`` 枚举；``max_model_calls`` 1~20（= 组织上限）；
      ``max_tool_rounds`` 0~10 且 direct 必须 0；``max_visible_tools`` 0~50；
      ``timeout_seconds`` 1~600；另外拒绝超过**该模式硬上限**的值（运行期会夹到上限，
      下发越界值等于让 UI 显示一个不会生效的预算）；
    * 已存在草稿 → 原地更新（内容无变化则不造新版本）；已校验/已发布 → 新建草稿；
    * 权限 ``configs:write`` + CSRF + 作用域；写审计 ``runner.policy.draft``。
    """
    principal.require(Permission.CONFIGS_WRITE)
    _load_runtime(db, payload.runtime_id)
    principal.require_scoped(
        Permission.CONFIGS_WRITE, resolve_runtime_scope_chain(db, payload.runtime_id)
    )
    values = payload.model_dump(
        exclude={"runtime_id", "change_summary"}, exclude_none=True
    )
    if not values:
        raise ApiError(400, "EMPTY_PATCH", "PUT 至少要包含一个 runner 策略字段")
    result = runner_policy_service.draft_policy(
        db,
        runtime_id=payload.runtime_id,
        values=values,
        change_summary=payload.change_summary,
        created_by=principal.user_id,
    )
    if not result["unchanged"]:
        record_audit(
            db, action="runner.policy.draft", target_type="config_version",
            target_id=result["version_id"], outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            before={"runner": result["base_runner"]},
            after={"runner": result["runner"]},
            detail={
                "runtime_id": payload.runtime_id,
                "template_id": result["template_id"],
                "template_created": result["template_created"],
                "reused_draft": result["reused_draft"],
                # 审计只落摘要哈希 + 变更字段名 + 模式（策略值本身不整段落审计）。
                "mode": result["runner"]["mode"],
                "changed_fields": [
                    path for path in result["changed_paths"] if path.startswith("runner.")
                ][:20],
            },
        )
    return ok(
        request,
        runner_policy_service.draft_payload(db, payload.runtime_id, result),
    )


@router.post("/runner-policy/publish", response_model=DataEnvelope[RunnerPolicyPublishOut],
             summary="发布 Runner 策略草稿（复用校验+发布管线）")
def publish_runner_policy(
    payload: RunnerPolicyPublishRequest,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
):
    """复用既有 **validate → publish** 管线（同一状态机、同一下发链路）。

    * ``configs:publish`` 角色权限 + 覆盖模板作用域（runtime 模板按三级 scope chain 判定）；
    * 校验不通过 → ``400 RUNNER_POLICY_INVALID``（版本保持 draft，不会下发）；
    * 目标 Runtime 的实际下发由既有 ``publish_version`` 完成（desired 指针 + 对账
      pending），本接口不另造下发通道；
    * 审计 ``runner.policy.publish``。``runtime_id`` 可选：给出时额外返回发布后的
      生效策略，便于 UI 一键核验「发布即生效」。
    """
    # M-09 审查 MAJOR-2：发布**前**用真实解析预演「发布后生效值」——策略版本的 runner 段
    # 发出去以后必须就是该 Runtime 的生效策略，否则 409（附 reason / 当前生效值 / 层序），
    # 同 scope 存在第二份 runtime 模板、或版本不属于该 Runtime 时绝不静默 200。
    # 说明写在注释而不是 docstring：docstring 会进 OpenAPI 的 operation description，
    # 改它就得连带重新导出契约（会把并行卡在飞的 spec 变更一起带进本卡）。
    principal.require(Permission.CONFIGS_PUBLISH)
    version = db.get(ConfigVersion, payload.version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    if template.scope_type == "global":
        principal.require_global(Permission.CONFIGS_PUBLISH)
    else:
        principal.require_scoped(
            Permission.CONFIGS_PUBLISH, [(template.scope_type, template.scope_id)]
        )

    runtime_id = payload.runtime_id or (
        template.scope_id if template.scope_type == "runtime" else None
    )
    outcome = config_service.validate_version(db, version.id)
    if not outcome.valid:
        # 请求将以异常结束（依赖层 rollback）→ 失败审计必须显式提交才留得住
        # （AUD-006 M-1：统一走 record_failure_audit_committed）。
        record_failure_audit_committed(
            db, action="runner.policy.publish", target_type="config_version",
            target_id=version.id, actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            # SEC-005：发布被拒 = 未发布 → 仍未发布（结论与错误码进快照）。
            before={"status": version.status},
            after={"status": version.status, "published": False,
                   "error_count": len(outcome.errors)},
            detail={"errors": outcome.errors[:20], "runtime_id": runtime_id},
        )
        raise ApiError(
            400,
            "RUNNER_POLICY_INVALID",
            "策略版本校验未通过，未下发",
            details={"errors": outcome.errors[:20], "version_id": version.id},
        )
    # MAJOR-2：发布**前**用真实解析预演「发布后生效值」。策略版本的 runner 段发出去以后
    # 必须就是该 Runtime 的生效策略；不成立 → 409 显式报错（不静默 200）。正常路径下策略层
    # 已按模板身份拿最高优先级，这里是「发布≠生效」的最后一道显式信号。
    policy_body = json.loads(version.body_json)
    policy_runner = (
        policy_body.get("runner") if isinstance(policy_body, dict) else None
    )
    if (
        runtime_id is not None
        and template.scope_type == "runtime"
        and isinstance(policy_runner, dict)
        and policy_runner
    ):
        runner_policy_service.assert_publish_takes_effect(
            db, runtime_id=runtime_id, version=version, expected=policy_runner
        )

    published, affected = config_service.publish_version(
        db, version_id=version.id, publisher_id=principal.user_id
    )
    record_audit(
        db, action="runner.policy.publish", target_type="config_version",
        target_id=version.id, outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before={"status": "validated"},
        after={"status": published.status, "affected_runtime_ids": affected},
        detail={"runtime_id": runtime_id, "template_id": template.id},
    )
    return ok(
        request,
        RunnerPolicyPublishOut(
            version=ConfigVersionOut(**config_service.version_payload(published)),
            affected_runtime_ids=affected,
            runtime_id=runtime_id,
            effective_runner=(
                runner_policy_service.effective_runner(db, runtime_id)
                if runtime_id is not None
                else None
            ),
        ).model_dump(),
    )


@router.post("/runner-policy/test", response_model=DataEnvelope[RunnerPolicyTestOut],
             status_code=202, summary="用候选 Runner 策略跑隔离测试（L4 式）")
def test_runner_policy(
    payload: RunnerPolicyTestRequest,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """在**发布之前**用候选策略试跑（UI-12「测试」按钮）。

    复用测试中心：创建一个 L4（``agent_e2e``）TestRun，``test_session_id`` 与生产
    session 严格隔离（``test:<runtime>:<run_id>``，TEST-001），由控制面下发给 Runtime
    的真实 flash 内核执行；候选策略随请求下发，运行期只在策略字段上覆盖生效配置
    （不能借测试改 engine / 恢复预算）。

    * 权限 ``tests:write`` + Runtime 作用域；写操作需 ``Idempotency-Key``（与
      ``POST /runtimes/{id}/tests`` 同口径）；
    * 候选策略按与 PUT 相同的规则校验（不合法的预算不会被打到设备上）；
    * 返回 202 + 测试 Job（``status=queued``）+ 本次实际使用的策略与测试超时；
      真实计数/结论随控制面回报写入（``GET /tests/{id}`` 或同一响应体的 ``metrics``）。
    """
    principal.require(Permission.TESTS_WRITE)
    key = _require_idempotency(idempotency_key)
    _load_runtime(db, payload.runtime_id)
    principal.require_scoped(
        Permission.TESTS_WRITE, resolve_runtime_scope_chain(db, payload.runtime_id)
    )
    values = payload.model_dump(
        exclude={
            "runtime_id", "prompt", "tool_policy", "save_transcript", "tools",
        },
        exclude_none=True,
    )
    # 合并基准：有草稿就按草稿（UI 表单里看到的就是草稿），否则按当前生效策略。
    current = (
        runner_policy_service.draft_runner(db, payload.runtime_id)
        or runner_policy_service.effective_runner(db, payload.runtime_id)
    )
    candidate = runner_policy_service.validate_candidate(values, current=current)
    # 策略里的 timeout 是**单次执行**预算，测试 Job 也用它（受测试中心 300s 上限约束）；
    # 被夹住时如实回报实际值，不让 UI 以为跑的是 600s。
    timeout_seconds = min(int(candidate["timeout_seconds"]), TEST_TIMEOUT_CAP_SECONDS)

    run, replayed = test_service.create_test_run(
        db,
        runtime_id=payload.runtime_id,
        level=TEST_LEVEL_AGENT,
        mode=str(candidate["mode"]),
        prompt=payload.prompt,
        tool_policy=payload.tool_policy,
        timeout_seconds=timeout_seconds,
        save_transcript=payload.save_transcript,
        idempotency_key=key,
        created_by=principal.user_id,
        tools=payload.tools,
        # 下发**已解析的完整候选策略**：测试跑的就是回显给 UI 的那份策略，而不是
        # 「候选 + 运行期自己再合并一次」——测试结论必须与展示的策略一一对应。
        runner_policy=dict(candidate),
    )
    if not replayed:
        record_audit(
            db, action="runner.policy.test", target_type="test_run", target_id=run.id,
            outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            before={"test_started": False, "policy_version": None},
            after={"test_started": True, "test_run_id": run.id,
                   "runtime_id": payload.runtime_id, "mode": candidate["mode"]},
            detail={
                "runtime_id": payload.runtime_id,
                "level": TEST_LEVEL_AGENT,
                "mode": candidate["mode"],
                "policy": candidate,
                "timeout_seconds": timeout_seconds,
            },
        )
    else:
        # 幂等重放：返回既有测试任务（200），策略取当初下发给设备的那份，不重新解析。
        stored = test_service.request_payload(run).get("runner_policy") or {}
        if stored:
            candidate = {**candidate, **stored}
        response.status_code = 200
    return ok(
        request,
        RunnerPolicyTestOut(
            test=TestOut(**test_service.serialize(run)),
            policy=candidate,
            policy_source="candidate",
            timeout_seconds=timeout_seconds,
        ).model_dump(),
    )
