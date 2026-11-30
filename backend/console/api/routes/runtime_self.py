"""Runtime 自服务端点：Provider SecretRef 取值（DEF-PV001-01）+ 决策审计上报（P2-1）。

背景：``provider.api_key_ref`` 是 Console 密钥管理里的 SecretRef 名（非明文，配置体
Schema 也禁止明文）。Runtime 无主密钥，无法自行解密；此前的 V1 只是「占位字段」，
结果生产路径靠 ``FA_PROVIDER_API_KEY``、测试中心执行路径两条都没有 → 带密钥端点恒 401。

本端点把「密钥管理取值」接成 Runtime 可用的能力，且**只给它必须的那一把钥匙**：

- 鉴权：设备凭据（``X-Device-Credential``，device_type=runtime，一次性 enrollment 签发）；
  不经用户会话/CSRF（Runtime 没有用户身份），因此路径列入中间件的设备身份白名单；
- 收窄：只能解析**该 Runtime 生效配置里实际引用过**的 SecretRef 名
  （``provider.api_key_ref`` / ``provider.vision.api_key_ref`` / ``providers[].api_key_ref``），
  其余一律不可解析 —— 单个 Runtime 被攻破也拿不到别的密钥；
- 审计：每次解析逐条写 ``secret.resolve``（含运行期身份、结果），**永不记录明文**；
- 响应：``Cache-Control: no-store``，明文只在这一次响应体里出现。

生产 ``/v1/execute`` 与测试中心 L1~L4 走同一个 Runtime 侧解析函数
（``runtime/provider_credentials.resolve_provider_api_key``），本端点是两者共用的取值源。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from console.api.deps import DbSession, client_ip, request_id
from console.api.errors import ApiError
from console.db.models import ConfigVersion, Runtime
from console.services import (
    channel_audit_service,
    runtime_service,
    secret_injection,
    secret_service,
)
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, record_audit
from shared.protocols.channel_audit import MAX_EVENTS_PER_BATCH

logger = logging.getLogger("flashagent.console.api.runtime_self")

router = APIRouter(tags=["runtime-self"])

CREDENTIAL_HEADER = "X-Device-Credential"
MAX_REFS = 8
MAX_REF_LEN = 128


class ProviderSecretResolveIn(BaseModel):
    refs: list[str] = Field(default_factory=list, max_length=MAX_REFS)


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _effective_config_body(db: Session, runtime: Runtime) -> dict[str, Any]:
    """生效配置 body：``applied_config_json`` 优先，其次 applied 版本 body。

    与 Runtime 侧 ``effective_config()`` 同源（实际在跑的那份），这样「允许解析哪些
    SecretRef」与「真的会用哪些 SecretRef」一致，不会因为草稿/未来版本放行。
    """
    body = _json_dict(runtime.applied_config_json)
    if body:
        return body
    if runtime.applied_version_id:
        version = db.get(ConfigVersion, runtime.applied_version_id)
        if version is not None:
            return _json_dict(version.body_json)
    return {}


def _referenced_secret_refs(body: dict[str, Any]) -> set[str]:
    """生效配置里出现的全部 SecretRef 名（Provider + Channel settings）。

    v1.3.1 方案乙：企微通道的 ``settings.bot_secret_ref`` 与 provider ``api_key_ref``
    共用「只放行生效配置引用过的引用名」这条边界 —— Runtime 不能借端点探测别的密钥。
    """
    refs: set[str] = set()
    provider = body.get("provider") or {}
    if isinstance(provider, dict):
        for raw in (
            provider.get("api_key_ref"),
            (provider.get("vision") or {}).get("api_key_ref")
            if isinstance(provider.get("vision"), dict) else "",
        ):
            name = str(raw or "").strip()[:MAX_REF_LEN]
            if name:
                refs.add(name)
    for entry in body.get("providers") or []:
        if isinstance(entry, dict):
            name = str(entry.get("api_key_ref") or "").strip()[:MAX_REF_LEN]
            if name:
                refs.add(name)
    refs.update(
        name[:MAX_REF_LEN]
        for name in secret_injection.collect_channel_secret_refs(body)
    )
    return refs


def _audit(
    db: Session,
    request: Request,
    runtime: Runtime,
    *,
    ref: str,
    outcome: str,
    secret_id: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    """SEC-005 同口径：密钥类审计只记元数据，明文永不落审计。"""
    record_audit(
        db,
        action="secret.resolve",
        target_type="secret",
        target_id=secret_id or ref,
        outcome=outcome,
        # 设备身份不是 fa_users 行：actor_id 留空（FK），运行期身份落在 detail/after。
        actor_type="runtime",
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        before=NO_PRIOR_VALUE,
        after={"resolved": outcome == "success", "name": ref, "runtime_id": runtime.id}
        if outcome == "success" else NO_POST_VALUE,
        detail={"runtime_id": runtime.id, "ref": ref, **(detail or {})},
    )


@router.post(
    "/runtimes/self/provider-secrets:resolve",
    summary="Runtime 自取 Provider SecretRef 明文（设备凭据；仅限生效配置引用过的引用名）",
)
def resolve_provider_secrets(
    request: Request,
    payload: ProviderSecretResolveIn,
    db: DbSession,
    credential: str | None = Header(default=None, alias=CREDENTIAL_HEADER),
):
    if not credential:
        raise ApiError(401, "DEVICE_CREDENTIAL_REQUIRED", "缺少设备凭据")

    # 设备身份鉴权：只接受 runtime 类型；revoked/过期一律 401（authenticate_device 内）
    runtime_id = runtime_service.authenticate_device(db, credential, device_type="runtime")
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:  # pragma: no cover - authenticate_device 已保证存在
        raise ApiError(401, "DEVICE_REVOKED", "Runtime 不存在")

    allowed = _referenced_secret_refs(_effective_config_body(db, runtime))
    secrets: dict[str, str] = {}
    unresolved: list[str] = []
    seen: set[str] = set()
    for raw in payload.refs[:MAX_REFS]:
        ref = str(raw or "").strip()[:MAX_REF_LEN]
        if not ref or ref in seen:
            continue
        seen.add(ref)
        if ref not in allowed:
            # 不可解析的原因（越权/不存在）对 Runtime 一律同名，避免探测密钥是否存在。
            unresolved.append(ref)
            _audit(db, request, runtime, ref=ref, outcome="denied",
                   detail={"reason": "ref_not_referenced_by_effective_config"})
            logger.warning(
                "provider secret resolve denied runtime=%s ref=%s", runtime.id, ref
            )
            continue
        secret = secret_injection.find_secret_by_ref(db, ref)
        if secret is None:
            unresolved.append(ref)
            _audit(db, request, runtime, ref=ref, outcome="failure",
                   detail={"reason": "secret_not_found"})
            logger.warning(
                "provider secret resolve missing runtime=%s ref=%s", runtime.id, ref
            )
            continue
        try:
            value = secret_service.decrypt_secret(secret)
        except ApiError as exc:
            unresolved.append(ref)
            _audit(db, request, runtime, ref=ref, outcome="failure", secret_id=secret.id,
                   detail={"reason": exc.code})
            logger.warning(
                "provider secret decrypt failed runtime=%s ref=%s code=%s",
                runtime.id, ref, exc.code,
            )
            continue
        if not value:
            unresolved.append(ref)
            _audit(db, request, runtime, ref=ref, outcome="failure", secret_id=secret.id,
                   detail={"reason": "empty_value"})
            continue
        secrets[ref] = value
        _audit(db, request, runtime, ref=ref, outcome="success", secret_id=secret.id,
               detail={"key_version": secret.key_version})

    body = {
        "data": {
            "runtime_id": runtime.id,
            "secrets": secrets,
            "unresolved": unresolved,
        },
        "request_id": request_id(request),
    }
    logger.info(
        "provider secret resolve runtime=%s requested=%s resolved=%s unresolved=%s",
        runtime.id, len(seen), len(secrets), len(unresolved),
    )
    # 明文只此一次：禁止任何中间缓存/代理存副本。
    return JSONResponse(
        content=body,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


# ---------------------------------------------------------------------------
# 通道决策审计（v1.3.1 AUDIT-FIX P2-1）
#
# 为什么需要本端点：真实企微卡片/文本决策发生在 **Runtime 进程内**（Console 不参与
# 状态机），此前只留 Runtime 本地 JSONL，Console ``/audit-events`` 的
# ``channel.approve`` 审计窗口对企微决策是 **0 行** —— 合规主记录缺失「谁在企微
# 批准/拒绝了什么」。Runtime 决策完成后按设备凭据上报，Console 落同一张
# ``fa_audit_events``（action/target_type 与 Console 决策审计同源），审计面一条时间线。
# ---------------------------------------------------------------------------

class ChannelDecisionAuditIn(BaseModel):
    events: list[dict[str, Any]] = Field(
        default_factory=list, max_length=MAX_EVENTS_PER_BATCH
    )


@router.post(
    "/runtimes/self/channel-decisions:audit",
    summary="Runtime 上报通道决策审计（设备凭据；落 fa_audit_events 的 channel.approve）",
)
def ingest_channel_decision_audit(
    request: Request,
    payload: ChannelDecisionAuditIn,
    db: DbSession,
    credential: str | None = Header(default=None, alias=CREDENTIAL_HEADER),
):
    """落库 Runtime 侧的审批决策审计（成功 / 失败 / 拒绝均留痕）。

    鉴权与 ``provider-secrets:resolve`` 同一口径（设备凭据，device_type=runtime）；
    结构非法的事件只计数跳过（``invalid``），不拒绝整批 —— 审计是旁路，不能把一次
    合法决策因为一条脏事件变成失败。``runtime_id`` 一律取连接身份。
    """
    if not credential:
        raise ApiError(401, "DEVICE_CREDENTIAL_REQUIRED", "缺少设备凭据")
    runtime_id = runtime_service.authenticate_device(db, credential, device_type="runtime")
    result = channel_audit_service.ingest_events(
        db, runtime_id=runtime_id, events=payload.events
    )
    db.commit()
    if result["created"] or result["invalid"]:
        logger.info(
            "channel decision audit ingested runtime=%s created=%s duplicate=%s invalid=%s",
            runtime_id, result["created"], result["duplicate"], result["invalid"],
        )
    return {
        "data": {"runtime_id": runtime_id, **result},
        "request_id": request_id(request),
    }
