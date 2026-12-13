"""Runtime HTTP 服务（容器内进程）+ M2 管理客户端入口。

- `/health`、`/ready`：容器健康检查（含已应用配置摘要）；
- `POST /v1/execute`：用本地最新**已验证配置**（applied / last_good）执行一次请求；
  即使 Console 断连也能继续服务（AT-011）；
- `GET /v1/config`、`GET /v1/sessions/{key}`、`GET /v1/control`：本地可观测性；
- lifespan 中按环境变量启动 WSS 管理客户端（注册 / 心跳 / 配置双阶段 / 遥测）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from runtime.approvals import (
    RISK_BUSINESS_WRITE,
    RISK_ORDER,
    RISK_PRIVILEGED,
    CallFingerprintError,
    ToolApprovalPolicy,
    approval_digest,
    canonical_calls,
    describe_risk,
    highest_risk,
    resolve_declared_risk,
    risk_requires_approval,
    strict_bool,
    verify_approval_credential,
)
from runtime.comparison import Comparison, ComparisonError, compare_engines, normalize_engines
from runtime.conversation_builder import (
    RecordingProvider,
    build_run_request,
    config_snapshot_id,
    context_budget_with_prompt,
    fit_conversation_context,
    merge_session_messages,
    profile_summary,
    snapshot_configuration,
    tool_catalog_summary,
)
from runtime.confirmations import (
    ACTION_COMPARE_REAL_WRITE,
    ConfirmationError,
    ConfirmationStore,
)
from runtime.dry_run import DRY_RUN_FLAG, DryRunToolExecutor, summarize_tool_results

from runtime.channel_audit import ChannelDecisionAuditClient
from runtime.channel_tools import build_channel_tool_payloads
from runtime.channels.manager import ChannelManager
from runtime.channels.runner_result import ChannelRunContext, ChannelRunResult
from runtime.channels.wecom import is_write_task
from runtime.http_tool import build_http_tools
from runtime.tool_audit import ToolAuditWriter
from runtime.local_exec import (
    DESCRIPTION as LOCAL_EXEC_DESCRIPTION,
    PARAMETERS as LOCAL_EXEC_PARAMETERS,
    TOOL_NAME as LOCAL_EXEC_TOOL_NAME,
    local_exec_auto_approve,
    local_exec_enabled,
    make_local_exec_handler,
)
from runtime.local_tools import (
    LocalTool,
    LocalToolExecutor,
    registered_tools,
)
from runtime.config_store import RuntimeStateStore, resolve_provider_identity
from runtime.context_budget import (
    ContextBudget,
    estimate_tokens,
    fit_context,
    is_reset_command,
)
from runtime.control_client import RuntimeClientConfig, RuntimeControlClient
from runtime.media_context import (
    MAX_INLINE_IMAGE_BYTES,
    ImagePlan,
    MediaOutcome,
    image_data_url,
    image_total_bytes_limit,
    parse_attachments,
    plan_image_injection,
    prepare_model_input,
    resolve_workspace_root,
)
from runtime.modes import resolve_policy
from runtime.provider import OpenAICompatibleProvider
from runtime.provider_credentials import (
    SOURCE_NONE,
    provider_api_key_ref,
    resolve_provider_api_key,
)
from runtime.runner_factory import RunnerFactory
from runtime.secret_ref import SecretRefError, redact_ref, resolve_api_key
from runtime.test_executor import sanitized_config
from runtime.tool_runtime import (
    build_mcp_executor,
    build_tool_executor,
    classify_tool_semantics,
    resolve_authorized_tools,
    resolve_denied_tools,
    resolve_mcp_url,
    write_tools_allowed,
)
from runtime.tool_selector import ToolSelector
from runtime.types import ExecutionMode, ModelCallRequest, RunRequest, StopReason, ToolSpec
from shared.logging_setup import configure_logging
from shared.protocols.config_schema import HTTP_TOOL_CAPABILITY
from shared.protocols.internal_auth import check_internal_token
from shared.protocols.providers import (
    VISION_MODE_DELEGATED,
    coerce_token_limit,
    resolve_vision_route,
)
from shared.protocols.runner_policy import visible_tools_limit
from shared.protocols.tool_audit import TOOL_AUDIT_CAPABILITY
from shared.protocols.tests import RUNTIME_EQUIVALENT_CAPABILITY

logger = logging.getLogger("flashagent.runtime.service")

RUNTIME_VERSION = "0.1.0"

#: 企微通道相关能力（只有真正装配了 ``ChannelManager`` 才声明；MINOR-06）。
CHANNEL_CAPABILITIES = ("wecom_ws", "channels")


def drop_trailing_duplicate_user_instruction(
    history: list[dict[str, Any]], incoming: dict[str, Any]
) -> list[dict[str, Any]]:
    """BUG-R3-001 MINOR-01：重试时同一 user 指令只能出现一次。

    带 ``session_key`` 的请求会把历史与本次 user 轮拼在一起（``history + messages[-1:]``）。
    修复失败重试路径之前，失败尝试也会把 user 轮落盘，于是重试请求的 ``messages`` 里同一
    指令出现两次（实测 ``roles=["user","user"]``）——对带写工具的通道，这有诱导**同一轮内
    重复工具调用**的风险（``EffectLedger`` 的幂等键 ``name:call.id`` 不跨调用去重）。

    根因已在写入口修掉（失败尝试不落 user 轮）；这里保留一层**读取侧兜底**：丢弃历史末尾
    与本次指令逐字相同的 user 轮，覆盖两类存量数据 —— 修复前写入的会话文件，以及任何
    未来重新引入「失败也落 user 轮」的路径。只在历史末尾连续同文 user 轮时生效，
    ``user → assistant`` 交替的正常多轮对话不受影响。
    """
    role = incoming.get("role")
    content = str(incoming.get("content") or "")
    if role != "user" or not content:
        return history
    trimmed = list(history)
    while trimmed:
        last = trimmed[-1]
        if last.get("role") != "user" or str(last.get("content") or "") != content:
            break
        trimmed.pop()
    return trimmed


class ExecuteRequest(BaseModel):
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=200)
    mode: ExecutionMode = ExecutionMode.FAST_TOOL
    tools: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    max_model_calls: int | None = Field(default=None, ge=0, le=64)
    max_tool_rounds: int | None = Field(default=None, ge=0, le=16)
    session_key: str = Field(default="", max_length=128)
    timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    context_window: int | None = Field(default=None, ge=4096, le=1048576)
    # 人类指令 t_e8b3677c 第 3 点：通道对话注入的 system_prompt（Profile 拼装结果 +
    # 模型自述行）。上限与 Profile 拼装上限同值（``PROFILE_PROMPT_MAX_CHARS``）。
    system_prompt: str | None = Field(default=None, max_length=65536)
    # --- 工具链与风险级审批（AUD-001/002/003） ---
    #: 人已批准的待审批工具调用（通道审批通过后的重放）。Runtime 按原 call_id/参数
    #: **真实执行**并把结果回填给模型，AUD-001 的「批准 = 有副作用」由此闭合。
    #: MINOR-1：非空时**必须**同时提供 ``approval_id`` + ``approval_credential``
    #: （审批状态机签发的 HMAC），否则拒绝执行 —— 内网令牌持有者不能自造已批准调用。
    approved_tool_calls: list[dict[str, Any]] = Field(default_factory=list, max_length=16)
    #: 这批调用所属的审批单号（审批凭据的绑定对象）。
    approval_id: str = Field(default="", max_length=64)
    #: 审批凭据：``HMAC(密钥, approval_id + 调用指纹序列)``，由通道审批状态机在
    #: 「人已批准」时签发；Runtime 逐字节校验（含工具名/参数指纹），防伪造/防篡改。
    approval_credential: str = Field(default="", max_length=128)
    #: 写工具是否可进入 Schema/执行器。默认 False（直接 API 调用保持 fail-closed，
    #: 写工具照旧被剔除）；通道因自带审批状态机而置 True —— 开启≠免审批，
    #: 风险级闸门仍会在执行前挂起（见 ``write_authorized``）。
    write_enabled: bool = False
    #: **不再具备授权力**（R2 MAJOR-N1）：整体免审批只由**服务端上下文**给出
    #: （通道配置显式 ``write_approval_required=false``）或 Dry Run。直接 ``/v1/execute``
    #: 带 ``write_authorized=true`` 不会得到任何免审批效果——写工具照常挂起；要真实写
    #: 必须走 ``approval_id + approval_credential + approved_tool_calls``（审批单范围）。
    #: 字段保留仅为兼容旧请求体（避免 422 噪声），值一律被忽略并记 warning。
    write_authorized: bool = False
    #: FR-013 Dry Run：写工具以 mock 替代（不出网、无副作用、不进效果账本），
    #: 只读工具照常真实执行；结果 metadata 标记 ``dry_run`` 与实测计数。
    dry_run: bool = False
    # t_fd917460：通道入站附件（图片/文件/语音/视频）。只接受**工作区相对路径**，
    # 在 ``_execute`` 里按工作区 realpath 白名单校验（防任意文件读取）。
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=10)
    # FA-05: optional software-checked business assertion; never inferred from keywords.
    business_assertion: dict[str, Any] | None = None


class CompareRequest(ExecuteRequest):
    """FR-013 对比执行：同一任务分别用 flash / native 跑一遍。

    ``dry_run`` 默认 **True**：对比要跑两次，真实写会被业务系统执行两次（效果账本按
    「工具 + 参数 + 会话」记账，两引擎若发同样参数会被判同一意图而只写一次 —— 但引擎
    之间参数不同/工具不同就会各写一次，所以默认仍是 Dry Run）。

    ``dry_run=false``（真实写）**必须**持有二次确认闸的凭据（审查 MAJOR-3）：
    先 ``POST /v1/compare/confirmation``（同一份 body）拿一次性 token，再
    ``POST /v1/compare/confirmation/{id}/confirm`` 二次确认，最后带
    ``X-Confirmation-Id`` + ``X-Confirm-Token`` 调本接口；缺凭据一律 403。

    对照执行同样受审批语义约束（R2 MAJOR-N1）：请求体的 ``write_authorized`` 不授予
    任何免审批权限，工具级闸门仍按「审批单列出的调用 + 内容指纹」判定。
    """

    dry_run: bool = True
    engines: list[str] = Field(default_factory=lambda: ["flash", "native"], max_length=2)


def _idempotency_fields(raw: Any) -> tuple[str, ...] | None:
    """解析调用方声明的 ``idempotency_fields``（N6）。

    - 缺省 / ``None`` / 非列表 → ``None``（用全部参数做意图摘要，现状口径）；
    - 字符串列表 → 只取这些参数（业务主键），忽略易变字段；
    - 显式空列表 → ``()``（等于「没有业务主键」，全部调用会撞同一个键 —— 想做
      「不合并」请用 ``dedupe=false``，这里保持 fail-closed：宁可过度合并，不双写）。
    """
    if raw is None or isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        return None
    return tuple(str(item) for item in raw if str(item).strip())


def compare_intent(payload: CompareRequest, *, engines: list[str] | None = None) -> dict:
    """对比执行的可确认意图（发起确认与执行侧**重算同源**）。

    只绑 confirmation_id 会被偷换（拿一次无害对比的确认去跑另一个任务），所以把
    引擎集合、模式、工具面、messages/system_prompt 摘要与会话都纳入摘要。

    N5（R2 MINOR）：工具**参数 Schema**（客户端可控，直接决定模型能发出的写参数）
    与执行面开关（``write_enabled``/``write_authorized``/``approved_tool_calls``/
    预算上限）同样是"这次要写什么"的一部分，必须进摘要 —— 否则换个参数定义就能
    借旧凭据写出另一批副作用。工具名列表保留（可读性），参数走 sha256（体积可控）。
    """
    normalized = engines if engines is not None else list(payload.engines)
    encoded_messages = json.dumps(
        payload.messages or [], ensure_ascii=False, sort_keys=True, default=str
    )
    # 工具面：含 parameters/description（不只是名字），规范化后取摘要。
    encoded_tools = json.dumps(
        payload.tools or [], ensure_ascii=False, sort_keys=True, default=str
    )
    encoded_approvals = json.dumps(
        payload.approved_tool_calls or [], ensure_ascii=False, sort_keys=True, default=str
    )
    return {
        "engines": sorted({str(item) for item in normalized}),
        "mode": payload.mode.value,
        "tools": sorted(str(item.get("name") or "") for item in payload.tools),
        "tools_sha256": hashlib.sha256(encoded_tools.encode("utf-8")).hexdigest(),
        "messages_sha256": hashlib.sha256(encoded_messages.encode("utf-8")).hexdigest(),
        "system_prompt_sha256": hashlib.sha256(
            (payload.system_prompt or "").encode("utf-8")
        ).hexdigest(),
        # 执行面开关：是否允许写、是否已授权、已批准的调用、预算上限。
        "write_enabled": bool(payload.write_enabled),
        "write_authorized": bool(payload.write_authorized),
        "approved_tool_calls_sha256": hashlib.sha256(
            encoded_approvals.encode("utf-8")
        ).hexdigest(),
        "max_model_calls": payload.max_model_calls,
        "max_tool_rounds": payload.max_tool_rounds,
        "session_key": payload.session_key,
    }


def _wrote_real_write(env: Any, comparison: Comparison) -> bool:
    """这次对比是否**真的**执行过写调用（N2 与 R4 调和后的唯一事实口径）。

    只认引擎 ``succeeded`` 会把「审批单重放已执行、随后 Provider 故障」误判成「没写」：
    审批重放发生在模型调用**之前**，写成之后无论引擎是否成功，业务系统已经变了。
    因此逐条看**已执行的工具结果**：非错误 + 风险级需要审批（注册表缺席的未知工具按
    ``privileged`` fail-closed）即算真实写。
    """
    registry = dict(getattr(env.run_request, "tool_risk_registry", None) or {})
    for outcome in comparison.outcomes.values():
        result = getattr(outcome, "result", None)
        for item in getattr(result, "tool_results", None) or []:
            if getattr(item, "is_error", False):
                continue
            name = str(getattr(item, "name", "") or "")
            if not name:
                continue
            # 注册缺席 = 服务端没有该工具的权威风险声明 → 按最严口径算写（fail-closed）。
            if risk_requires_approval(registry.get(name) or RISK_PRIVILEGED):
                return True
    return False


class CompareConfirmationConfirmRequest(BaseModel):
    """二次确认请求体：凭据 token 只在此处（与发起响应）出现，落盘只存 sha256。"""

    token: str = Field(min_length=1, max_length=256)


class ContextFitRequest(BaseModel):
    messages: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    tools: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    system_prompt: str | None = Field(default=None, max_length=65536)
    context_window: int = Field(default=32768, ge=4096, le=1048576)


class DrainRequest(BaseModel):
    resume: bool = False
    timeout_seconds: float = Field(default=10.0, ge=0, le=300)


def _internal_token() -> str:
    return os.environ.get("FA_RUNTIME_INTERNAL_TOKEN", "")


def _require_internal_token(presented: str | None) -> None:
    """B-03：管理口 fail-closed —— 口令缺失默认拒绝，不再短路校验。"""
    allowed, reason = check_internal_token(_internal_token(), presented)
    if not allowed:
        raise HTTPException(
            status_code=401,
            detail=reason,
            headers={"WWW-Authenticate": "RuntimeToken"},
        )


def _control_enabled(store: RuntimeStateStore) -> bool:
    explicit = os.environ.get("FA_CONTROL_ENABLED")
    if explicit is not None:
        return explicit not in {"0", "false", "False", ""}
    if not os.environ.get("FA_CONSOLE_URL"):
        return False
    return bool(os.environ.get("FA_ENROLLMENT_TOKEN") or store.load_credential())


def _budget_with_system_prompt(budget: ContextBudget, system_prompt: str | None) -> ContextBudget:
    """让注入的 system_prompt 完整生效（人类指令 t_e8b3677c 第 3 点）。

    默认预算 ``system_prompt_tokens = total/16``（32K 窗口约 2048 tokens）会把 3000+ 字符
    的 Profile 截断 —— 人格与业务约束被悄悄丢掉是最难排查的失效。这里按**实际长度**扩
    system 预算；只有当窗口连「Profile + 最小历史 + 工具 + 输出」都放不下时才回落默认预算
    （由 ``fit_context`` 截断并在 ``stats.system_prompt_truncated`` 如实标记）。
    """
    return context_budget_with_prompt(budget, system_prompt)


def _approved_call_digests(calls: Iterable[Any]) -> dict[str, str]:
    """把「人已批准的那批调用」换算成 ``call_id → 内容指纹``（R2 MAJOR-N1）。

    指纹由**服务端**从 ``name + arguments`` 现算（不采信请求里可能携带的 digest 字段）：
    审批放行只认「这条调用与批准的内容完全一致」，复用 ``call_id`` 换参数不放行。

    注：生产路径已由 :class:`ToolApprovalPolicy` 从**规范化**审批单条目（
    ``canonical_calls`` 的输出）派生同一摘要，不再经过原始键名；本函数保留为
    「主模型（call_id → 摘要）」口径的适配器与单测入口，别名键请先规范化再传入。
    """
    digests: dict[str, str] = {}
    for item in calls or ():
        if not isinstance(item, Mapping):
            continue
        call_id = str(item.get("id") or "").strip()
        if not call_id:
            continue
        digests[call_id] = approval_digest(item.get("name"), item.get("arguments"))
    return digests


def _payload_tool_spec(item: Mapping[str, Any]) -> ToolSpec | None:
    """请求体 ``tools[]`` → ``ToolSpec``（R2 等效字段：严格布尔 + fail-closed 判级）。

    请求体的风险声明**只对「服务器未知的工具」有意义**（未知工具没有执行器，调用会被
    ``TOOL_NOT_FOUND`` 拦下，不产生副作用）；服务器已知的工具（MCP 发现结果 / 内置
    注册表）一律以服务端声明为准，见 :func:`_apply_authoritative_risk`。

    判级口径与 MCP 声明同源（``resolve_declared_risk``）：没有 ``risk_level`` 也没有
    **严格布尔** ``read_only=True`` → ``privileged``（挂起审批），避免「不写字段」或
    「写个字符串 `"false"`」被读成只读而免审批。

    N6（main）：``idempotency_fields`` / ``dedupe`` 仍由调用方声明（效果账本口径）。
    """
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    declared_read_only = strict_bool(item.get("read_only"))
    if "read_only" in item and declared_read_only is None:
        logger.warning(
            "工具 %s 的 read_only 声明类型不合法（%r），按未声明处理（fail-closed）",
            name,
            item.get("read_only"),
        )
    risk_level = resolve_declared_risk(
        risk_value=item.get("risk_level"), read_only=declared_read_only
    )
    return ToolSpec(
        name=name,
        description=str(item.get("description") or ""),
        parameters=item.get("parameters") or {"type": "object", "properties": {}},
        read_only=declared_read_only is True,
        risk_level=risk_level,
        # N6：调用方可显式声明「哪几个参数算业务意图」/「该工具不做同参数合并」。
        idempotency_fields=_idempotency_fields(item.get("idempotency_fields")),
        dedupe=bool(item.get("dedupe", True)),
    )


def _apply_authoritative_risk(
    specs: list[ToolSpec],
    authoritative_specs: Iterable[ToolSpec],
) -> list[ToolSpec]:
    """服务端已知工具的风险级/只读性**覆盖**请求体声明（R2 MAJOR-N1 同源缺陷）。

    旧实现把请求体 ``tools[]`` 的 ``risk_level`` 当作该工具的风险级（``setdefault``
    顺序上请求体先命中），于是调用方把内置 ``local_exec`` 声明成
    ``read_only=true`` 就能跳过审批闸门。工具的风险级属于**服务端事实**：
    MCP ``tools/list`` 的声明或内置注册表说了算，请求体不得降级。
    """
    authoritative = {spec.name: spec for spec in authoritative_specs}
    merged: list[ToolSpec] = []
    for spec in specs:
        source = authoritative.get(spec.name)
        if source is None:
            merged.append(spec)
            continue
        merged.append(
            replace(
                spec,
                risk_level=source.effective_risk_level,
                read_only=bool(source.read_only),
            )
        )
    return merged


def _vision_provider(
    vision: dict[str, Any],
    *,
    timeout_seconds: float,
    secret_lookup: Mapping[str, str],
    main_has_key: bool,
) -> tuple[OpenAICompatibleProvider | None, str]:
    """构造「看图专用」Provider；返回 ``(provider, 失败原因)``。

    MAJOR-M2：凭证只接受**该用途自己的**密钥 —— ``vision.api_key_ref`` 的解析结果，
    或显式环境变量 ``FA_VISION_API_KEY``。**绝不**回落到主模型 ``api_key``（那会把主
    供应商的密钥发到另一家视觉供应商的端点）。无独立密钥时 fail-closed 并给出如实原因。
    """
    base_url = str(vision.get("base_url") or "")
    model = str(vision.get("model") or "")
    if not base_url or not model:
        return None, "视觉 provider 配置不完整（缺少 base_url 或 model）"
    ref = str(vision.get("api_key_ref") or "")
    try:
        if ref:
            api_key = resolve_api_key(ref, secret_lookup)
        else:
            api_key = os.environ.get("FA_VISION_API_KEY", "")
            if not api_key and main_has_key:
                raise SecretRefError(
                    "VISION_KEY_MISSING",
                    "视觉 provider 未配置独立密钥（vision.api_key_ref 或 FA_VISION_API_KEY），"
                    "已拒绝复用主模型密钥",
                )
    except SecretRefError as exc:
        logger.warning(
            "vision credential rejected code=%s ref=%s", exc.code, redact_ref(ref)
        )
        return None, exc.message
    return (
        OpenAICompatibleProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            # 视觉预解析是旁路调用：超时不超过主请求，留出主模型作答的时间。
            timeout_seconds=max(5.0, min(float(timeout_seconds), 60.0)),
        ),
        "",
    )


async def _describe_with(
    provider: OpenAICompatibleProvider,
    images: list[Any],
    prompt: str,
    workspace: Path,
) -> str:
    """调视觉模型把图片转成文字描述（data:base64 多模态，与主链路同一形态）。"""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for item in images:
        # MAJOR-M3：分片读取 + 分片 base64，避免大图整块内存翻倍。
        url = image_data_url(workspace / item.path, item.mime)
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    request = ModelCallRequest(
        messages=[{"role": "user", "content": blocks}],
        temperature=0.0,
        max_tokens=1024,
        stream=False,
    )
    response = await provider.complete(request)
    return str(response.content or "")


def plan_media_images(
    attachments: list[Any], vision: dict[str, Any], *, budget: ContextBudget
) -> ImagePlan:
    """图片注入计划：token 估算先落进 ``ContextBudget``，再 fit_context（MAJOR-M3）。

    四道闸：``vision.max_images`` → 单张 ``vision.max_bytes`` → 单请求图片总字节
    （``FA_VISION_MAX_TOTAL_BYTES``）→ ``ContextBudget.media_token_capacity``。
    任一越界即降级（跳过该张）并在回执里如实说明，绝不把超限图片塞进请求。
    """
    images = [item for item in attachments if item.kind == "image"]
    if not images or not vision.get("enabled"):
        return ImagePlan()
    return plan_image_injection(
        images,
        max_images=int(vision.get("max_images") or 0) or len(images),
        max_bytes=int(vision.get("max_bytes") or MAX_INLINE_IMAGE_BYTES),
        total_bytes=image_total_bytes_limit(),
        token_budget=budget.media_token_capacity,
    )


async def prepare_media_input(
    *,
    payload: ExecuteRequest,
    config: dict[str, Any],
    provider_conf: dict[str, Any],
    messages: list[dict[str, Any]],
    workspace_root: Path,
    attachments: list[Any] | None = None,
    errors: list[dict[str, Any]] | None = None,
    vision: dict[str, Any] | None = None,
    plan: ImagePlan | None = None,
    secret_lookup: Mapping[str, str] | None = None,
) -> MediaOutcome:
    """附件 → 模型请求上下文（原生多模态 / 双 provider / 如实回执）。

    附件解析、图片计划、vision 路由可以（也应该）由调用方在 ``fit_context`` **之前**
    做完再传进来 —— 否则图片 token 会游离在上下文预算之外（MAJOR-M3）。
    """
    if attachments is None:
        if not payload.attachments:
            return MediaOutcome(messages=[dict(message) for message in messages])
        attachments, errors = parse_attachments(payload.attachments, workspace=workspace_root)
    errors = list(errors or [])
    if vision is None:
        vision = resolve_vision_route(provider_conf, config.get("providers") or [])
    provider: OpenAICompatibleProvider | None = None
    describer = None
    if vision.get("enabled") and vision.get("mode") == VISION_MODE_DELEGATED:
        main_has_key = bool(
            str(provider_conf.get("api_key") or os.environ.get("FA_PROVIDER_API_KEY", ""))
        )
        provider, vision_error = _vision_provider(
            vision,
            timeout_seconds=payload.timeout_seconds,
            secret_lookup=secret_lookup or {},
            main_has_key=main_has_key,
        )
        if provider is None and vision_error:
            # 如实告知「为什么没解析」，绝不再偷偷用主模型密钥补位。
            vision = {**vision, "error": vision_error}

    async def _describe(images, prompt="") -> str:  # noqa: ANN001 - 局部闭包
        assert provider is not None
        return await _describe_with(provider, images, prompt, workspace_root)

    if provider is not None:
        describer = _describe

    try:
        outcome = await prepare_model_input(
            messages=messages,
            attachments=attachments,
            errors=errors,
            vision=vision,
            workspace=workspace_root,
            describe_images=describer,
            plan=plan,
        )
    finally:
        if provider is not None:
            await provider.aclose()
    outcome.mode = str(vision.get("mode") or outcome.mode)
    return outcome


def build_local_tools(
    config: dict[str, Any] | None,
    *,
    runtime_store: RuntimeStateStore,
    tool_audit_writer: ToolAuditWriter | None = None,
    audit_context: dict[str, Any] | None = None,
) -> list[LocalTool]:
    """Build the app-bound local tool set shared by channel and equivalent L4 paths."""
    tools = list(registered_tools(config))
    names = {tool.name for tool in tools}
    audit_kwargs: dict[str, Any] = {}
    if audit_context is not None and tool_audit_writer is not None:
        audit_kwargs["audit_sink"] = tool_audit_writer.record
        audit_kwargs["audit_context"] = lambda: audit_context
    local_exec_tool = LocalTool(
        name=LOCAL_EXEC_TOOL_NAME,
        handler=make_local_exec_handler(
            config_provider=runtime_store.effective_config,
            workspace_root_provider=runtime_store.workspace_root,
            **audit_kwargs,
        ),
        description=LOCAL_EXEC_DESCRIPTION,
        parameters=LOCAL_EXEC_PARAMETERS,
        read_only=False,
        risk_level=RISK_PRIVILEGED,
        enabled_for=local_exec_enabled,
    )
    if local_exec_tool.is_enabled(config) and local_exec_tool.name not in names:
        tools.append(local_exec_tool)
        names.add(local_exec_tool.name)
    for http_tool in build_http_tools(
        config_provider=runtime_store.effective_config, **audit_kwargs
    ):
        if http_tool.name in names or not http_tool.is_enabled(config):
            continue
        tools.append(http_tool)
        names.add(http_tool.name)
    return tools


def create_app(
    *,
    store: RuntimeStateStore | None = None,
    client: RuntimeControlClient | None = None,
    state_dir: str | None = None,
    enable_channels: bool = True,
) -> FastAPI:
    # FIX-J3-P1：容器里 ``flashagent.*`` 的 INFO 默认会被丢弃（uvicorn 只配置自己的
    # logger，root 无 handler）—— 入站/通道收敛的日志因此「不存在」，验收据此误判
    # 「热加载后不处理」。部署环境（镜像 ENV FA_LOG_LEVEL）在这里装配，测试/本地未
    # 设置该变量时是 no-op。
    configure_logging("runtime")
    root = state_dir or os.environ.get("FA_RUNTIME_STATE_DIR", "./var/runtime")
    runtime_store = store or RuntimeStateStore(root)
    # v1.2 F2（W1-4）：工具审计双写 —— 本地 JSONL（断网也不丢）+ 上报队列
    # （``RuntimeControlClient`` 的 TOOL_AUDIT 批次循环消费）。
    tool_audit_writer = ToolAuditWriter(store=runtime_store)
    control_client = client
    if control_client is None and _control_enabled(runtime_store):
        control_client = RuntimeControlClient(
            RuntimeClientConfig.from_env(), store=runtime_store
        )

    def _runtime_id() -> str:
        return (
            (control_client.runtime_id if control_client else "")
            or os.environ.get("FA_RUNTIME_ID", "")
            or "runtime-dev-1"
        )

    # SEC-007 语义 / MAJOR-3：对比真实写的二次确认凭据（落 Runtime 状态目录，
    # 重启后仍生效；token 只存 sha256，一次性消费）。
    confirmation_store = ConfirmationStore(os.path.join(root, "compare_confirmations.json"))

    def _require_startup_valid() -> None:
        """RT-001：启动校验未通过就拒绝执行（不再静默回落 env/内置默认）。"""
        if startup_validation.ok:
            return
        raise HTTPException(
            status_code=503,
            detail={
                "code": startup_validation.code or "STARTUP_SCHEMA_INVALID",
                "message": "启动期配置校验未通过，拒绝执行",
                "errors": startup_validation.errors,
            },
        )

    def _require_accepting_requests() -> None:
        """统一「能不能接一个会写业务的动作」的守卫（启动校验 + 排空）。

        N4（R2 MINOR）：确认端点的两道闸（``/v1/compare/confirmation`` 与
        ``/confirm``）此前只校验内部令牌，启动校验失败或排空期仍能签发/确认凭据，
        运维会误以为"闸已就绪"。现在四个入口（execute/compare/confirmation
        create/confirm）**同一口径**。
        """
        _require_startup_valid()
        if app.state.draining:
            raise HTTPException(status_code=503, detail="runtime 正在排空，不接收新任务")

    # DEF-008：通道运行时管理器 —— 随生效配置实例化企微长连接，并承接出站/审批动作。
    # MINOR-06：能力声明必须与实际装配一致；未装配时（``enable_channels=False``）
    # 不再声明 ``wecom_ws``/``channels``，Console readiness 的缺失检查才有意义。
    # v1.3.1 AUDIT-FIX P2-1：企微卡片/文本决策必须落 Console 审计（此前只留本地
    # JSONL，Console ``/audit-events`` 0 行）。审计出口指向按设备凭据上报的
    # ``ChannelDecisionAuditClient``；未接控制面（本地/单测）时不装配，决策照常。
    channel_audit_client = (
        ChannelDecisionAuditClient(
            console_url=lambda: control_client.config.console_url if control_client else "",
            credential=lambda: (getattr(control_client, "credential", None) or ""),
            runtime_id=_runtime_id,
            state_dir=root,
        )
        if control_client is not None
        else None
    )
    channel_manager = (
        ChannelManager(
            runtime_id=_runtime_id(),
            store=runtime_store,
            state_dir=os.path.join(root, "channels"),
            audit_sink=channel_audit_client.record if channel_audit_client else None,
        )
        if enable_channels
        else None
    )

    def _local_tools(
        config: dict[str, Any] | None,
        *,
        audit_context: dict[str, Any] | None = None,
    ) -> list[LocalTool]:
        """本 app 的内置工具（含配置开关过滤）：local_exec + HTTP 读写两工具。"""
        return build_local_tools(
            config,
            runtime_store=runtime_store,
            tool_audit_writer=tool_audit_writer,
            audit_context=audit_context,
        )

    def _capabilities() -> list[str]:
        if control_client is not None:
            base = list(control_client.config.capabilities)
        else:
            base = [
                "flash",
                "mcp",
                "config_two_phase",
                "telemetry",
                "fast_runner",
                HTTP_TOOL_CAPABILITY,
                TOOL_AUDIT_CAPABILITY,
                RUNTIME_EQUIVALENT_CAPABILITY,
            ]
        base = [item for item in base if item not in CHANNEL_CAPABILITIES]
        # v1.2 F2（W1-3）：``tools.http_request`` 的 Schema 与工具在**同一份代码**里，
        # 因此这个 build 一定认识该配置段；能力名必须上报，否则 Console 的能力门控
        # （``config_service.apply_capability_gating``）永远不会下发该段。
        # 显式补齐而不是只依赖默认清单：运维/测试可能整体替换
        # ``RuntimeClientConfig.capabilities``。
        if HTTP_TOOL_CAPABILITY not in base:
            base.append(HTTP_TOOL_CAPABILITY)
        # v1.2 F2（W1-4）：``TOOL_AUDIT`` 信封与工具审计在本 build 内实现；同样显式补齐，
        # 避免运维整体替换 ``capabilities`` 后 Console 侧看不到中心化审计。
        if TOOL_AUDIT_CAPABILITY not in base:
            base.append(TOOL_AUDIT_CAPABILITY)
        # FA-03：能力声明是 Console 拒绝旧 Runtime 的唯一可靠判据；自定义
        # capabilities 清单也必须显式补齐，禁止靠停滞的版本号推断。
        if RUNTIME_EQUIVALENT_CAPABILITY not in base:
            base.append(RUNTIME_EQUIVALENT_CAPABILITY)
        return base + (list(CHANNEL_CAPABILITIES) if channel_manager is not None else [])

    if control_client is not None:
        control_client.config.capabilities = _capabilities()

    # RT-001：启动读缓存配置 + Runtime ID 做 Schema 校验；非法时把结论落到
    # startup.json / 日志，并让 lifespan 拒绝进入服务状态（下一段）。
    from runtime.startup_validation import StartupSchemaError

    startup_validation = runtime_store.validate_startup(
        runtime_id=_runtime_id(),
        declared_runtime_id=(os.environ.get("FA_RUNTIME_ID") or None),
    )

    async def _channel_command(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """控制面 ``CHANNEL_COMMAND`` 分发（Console 的 channel API 走这里）。"""
        if channel_manager is None:
            return {"ok": False, "error_code": "CHANNELS_DISABLED",
                    "action": action}
        name = str(
            payload.get("channel") or payload.get("channel_name")
            or payload.get("channel_id") or ""
        )
        timeout = float(payload.get("timeout_seconds") or 15)
        if action == "state":
            return {"ok": True, "channel": channel_manager.state(name),
                    "channels": channel_manager.snapshot()}
        if action == "connect":
            return await channel_manager.connect(name, timeout_seconds=timeout)
        if action == "send":
            return await channel_manager.send(
                name,
                text=str(payload.get("text") or ""),
                chat_type=str(payload.get("chat_type") or "single"),
                chat_id=str(payload.get("chat_id") or ""),
                user_id=str(payload.get("user_id") or ""),
                trace_id=str(payload.get("trace_id") or ""),
            )
        if action == "test":
            return await channel_manager.test(
                name,
                text=str(payload.get("text") or ""),
                timeout_seconds=timeout,
                chat_type=str(payload.get("chat_type") or "single"),
                chat_id=str(payload.get("chat_id") or ""),
                user_id=str(payload.get("user_id") or ""),
            )
        if action == "approvals":
            return channel_manager.approvals(name)
        if action == "approve":
            approval_id = str(payload.get("approval_id") or "").strip()
            if not approval_id:
                return {"ok": False, "error_code": "APPROVAL_ID_REQUIRED", "action": action}
            # ``decided_by`` 由 Console 以当前登录用户名下发；缺省仅作兼容兜底。
            return await channel_manager.approve(
                name,
                approval_id=approval_id,
                approved=bool(payload.get("approved", True)),
                decided_by=str(payload.get("decided_by") or "console"),
            )
        return {"ok": False, "error_code": "UNKNOWN_CHANNEL_ACTION", "action": action}

    if control_client is not None:
        control_client.channel_manager = channel_manager
        control_client.channel_command_handler = _channel_command
    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN001, ANN202
        # RT-001：缺关键字段的配置不允许进入服务状态 —— 明确错误日志 + 拒绝启动。
        if not startup_validation.ok:
            raise StartupSchemaError(startup_validation)
        task = None
        if control_client is not None:
            import asyncio

            task = asyncio.create_task(control_client.run_forever(), name="runtime-control")
        app.state.control_task = task
        # DEF-008：重启后按本地生效配置恢复通道长连接（不依赖 Console 在线）。
        if channel_manager is not None:
            try:
                await channel_manager.apply_config(runtime_store.effective_config() or {})
            except Exception:  # noqa: BLE001 - 通道恢复失败不影响 Runtime 主服务
                logger.warning("channel bootstrap failed", exc_info=True)
        try:
            yield
        finally:
            # RT-007 优雅停机：停止接收新任务 → 等待在途任务排空 → 关闭控制通道
            app.state.draining = True
            import asyncio

            drain_timeout = float(os.environ.get("FA_DRAIN_TIMEOUT_SECONDS", "10"))
            # asyncio.get_event_loop() 在非主线程/无运行循环时会抛 RuntimeError
            # （Python 3.13 实测关机路径报 "There is no current event loop in thread"），
            # 这里用 get_running_loop()：lifespan 一定运行在事件循环内。
            loop = asyncio.get_running_loop()
            deadline = loop.time() + drain_timeout
            while app.state.inflight > 0 and loop.time() < deadline:
                await asyncio.sleep(0.05)
            app.state.shutdown_orphans = app.state.inflight
            # DEF-008：先停通道长连接，再关控制通道（避免连接在控制面断开后被重连拉起）。
            try:
                if channel_manager is not None:
                    await channel_manager.aclose()
            except Exception:  # noqa: BLE001
                logger.warning("channel shutdown failed", exc_info=True)
            if control_client is not None:
                await control_client.stop()
            if task is not None:
                task.cancel()
                try:
                    await task
                except (Exception, BaseException):  # noqa: BLE001
                    pass

    app = FastAPI(title="FlashAgent Runtime", version=RUNTIME_VERSION, lifespan=lifespan)
    app.state.store = runtime_store
    app.state.channel_manager = channel_manager
    app.state.control_client = control_client
    # RT-001：启动校验结论随 app 暴露（/health、/ready 与测试断言共用同一份）。
    app.state.startup_validation = startup_validation.as_dict()
    app.state.draining = False
    app.state.inflight = 0
    app.state.shutdown_orphans = 0

    @app.get("/health")
    def health() -> dict:
        summary = runtime_store.config_summary()
        return {
            # 存活（liveness）：进程能应答。配置是否合法看 startup_validation / ready。
            "status": "ok",
            "component": "runtime",
            "version": RUNTIME_VERSION,
            "applied_version_id": summary.get("applied_version_id"),
            "last_good_version_id": summary.get("last_good_version_id"),
            "config_loaded": runtime_store.effective_config() is not None,
            "config_valid": startup_validation.ok,
            "startup_validation": startup_validation.as_dict(),
        }

    @app.get("/ready")
    def ready() -> dict:
        # RT-001：启动校验未通过 = 不就绪（带明确错误码与逐条字段错误）。
        if not startup_validation.ok:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": startup_validation.code or "STARTUP_SCHEMA_INVALID",
                    "message": "启动期配置校验未通过，拒绝提供服务",
                    "errors": startup_validation.errors,
                    "status": startup_validation.status,
                },
            )
        config = runtime_store.effective_config() or {}
        provider_conf = config.get("provider") or {}
        provider_url = provider_conf.get("base_url") or os.environ.get("FA_PROVIDER_BASE_URL", "")
        if not provider_url:
            raise HTTPException(status_code=503, detail="provider 未配置")
        channels = channel_manager.snapshot() if channel_manager is not None else []
        return {
            "status": "ok",
            "runtime_id": _runtime_id(),
            "provider": provider_url,
            "runner_mode": (config.get("runner") or {}).get("engine")
            or os.environ.get("FA_RUNNER_MODE", "flash"),
            "applied_version_id": runtime_store.applied_version_id(),
            # DEF-008：通道可观测（长连接是否建立、重连次数、凭据是否就绪）
            "channels": channels,
            "capabilities": _capabilities(),
        }

    @app.get("/v1/channels")
    def list_channels() -> dict:
        """通道运行态（只读；不含任何密钥明文）。"""
        return {
            "runtime_id": _runtime_id(),
            "enabled": channel_manager is not None,
            "generation": channel_manager.applied_generation if channel_manager else 0,
            "applied_at": channel_manager.last_applied_at if channel_manager else None,
            "channels": channel_manager.snapshot() if channel_manager else [],
        }

    @app.post("/v1/channels/{channel_name}/send")
    async def send_channel_message(
        channel_name: str,
        payload: dict[str, Any],
        x_runtime_token: str | None = Header(default=None),
    ) -> dict:
        """出站发送（运维直连口；Console 走控制面 ``CHANNEL_COMMAND``）。"""
        _require_internal_token(x_runtime_token)
        if channel_manager is None:
            raise HTTPException(status_code=503, detail="channels disabled")
        return await channel_manager.send(
            channel_name,
            text=str(payload.get("text") or ""),
            chat_type=str(payload.get("chat_type") or "single"),
            chat_id=str(payload.get("chat_id") or ""),
            user_id=str(payload.get("user_id") or ""),
            trace_id=str(payload.get("trace_id") or ""),
        )

    @app.get("/v1/config")
    def get_config() -> dict:
        return {
            "summary": runtime_store.config_summary(),
            "config": sanitized_config(runtime_store.effective_config()),
            "source": "applied" if runtime_store.applied else (
                "last_good" if runtime_store.last_good else "env"
            ),
        }

    @app.get("/v1/sessions/{session_key}")
    def get_session(session_key: str) -> dict:
        record = runtime_store.get_session(session_key)
        if record is None:
            raise HTTPException(status_code=404, detail="session 不存在")
        return record

    @app.get("/v1/control")
    def control_status() -> dict:
        if control_client is None:
            return {"enabled": False}
        return {"enabled": True, **control_client.snapshot()}

    @app.post("/v1/execute")
    async def execute(
        payload: ExecuteRequest,
        request: Request,
        x_runtime_token: str | None = Header(default=None),
    ):
        _require_internal_token(x_runtime_token)
        _require_accepting_requests()
        app.state.inflight += 1
        try:
            return await _execute(payload)
        finally:
            app.state.inflight -= 1

    @app.post("/v1/compare")
    async def compare(
        payload: CompareRequest,
        x_runtime_token: str | None = Header(default=None),
        x_confirmation_id: str | None = Header(default=None, alias="X-Confirmation-Id"),
        x_confirm_token: str | None = Header(default=None, alias="X-Confirm-Token"),
    ) -> dict[str, Any]:
        """FR-013：同一任务分别用 flash / native 跑一遍，返回可比较的实际计数与延迟。

        - 同一份工具面/Provider/效果账本（``_prepare`` 共用），比的是**引擎**而不是配置；
        - ``allow_fallback=False``：native 不可用就如实降级（``degraded`` 里给原因），
          绝不拿 flash 的成绩冒充 native；native 的工具面未接入受保护执行器时直接
          ``available=false``（不绕 DryRun/效果账本执行）；
        - 默认 ``dry_run=true``：写工具 mock、只读工具真实执行，避免同任务两次真实写；
        - ``dry_run=false`` **必须**带二次确认闸凭据（``X-Confirmation-Id`` +
          ``X-Confirm-Token``，见 ``/v1/compare/confirmation``），否则 403；
        - 受内部令牌保护，且 Runtime 排空期拒绝新任务（与 ``/v1/execute`` 同口径）。
        """
        _require_internal_token(x_runtime_token)
        _require_accepting_requests()
        app.state.inflight += 1
        try:
            try:
                comparison = await _compare(
                    payload,
                    confirmation_id=x_confirmation_id,
                    confirmation_token=x_confirm_token,
                )
            except ComparisonError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            app.state.inflight -= 1
        return comparison.summary()

    # --- SEC-007 语义 / MAJOR-3：对比真实写的二次确认闸（三段式） ---
    @app.post("/v1/compare/confirmation")
    async def create_compare_confirmation(
        payload: CompareRequest,
        x_runtime_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """第一段：对**一份具体对比意图**发起确认，返回一次性 token（只回显一次）。

        请求体与随后要执行的 ``POST /v1/compare`` **完全相同**：服务端据此算
        ``intent_sha256``，执行时用同一份 body 重算，不符即拒绝（防偷换）。
        """
        _require_internal_token(x_runtime_token)
        _require_accepting_requests()
        if payload.dry_run:
            raise HTTPException(
                status_code=400,
                detail="dry_run=true 的对比没有真实写，不需要二次确认（确认闸只保护真实写）",
            )
        try:
            engines = normalize_engines(payload.engines)
        except ComparisonError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        intent = compare_intent(payload, engines=engines)
        try:
            record, token = confirmation_store.create(
                action=ACTION_COMPARE_REAL_WRITE, intent=intent
            )
        except ConfirmationError as exc:
            # N3：签发限流（429）/ TTL 非法（400）等存储层拒绝要如实映射，不能 500。
            logger.warning(
                "compare confirmation create denied code=%s", exc.code,
            )
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        logger.info(
            "compare confirmation created id=%s intent=%s engines=%s",
            record.id, record.intent_sha256[:12], engines,
        )
        return {
            **record.public(),
            "token": token,
            "engines": engines,
            "note": (
                "token 只回显一次；先 POST /v1/compare/confirmation/{id}/confirm 二次确认，"
                "再带 X-Confirmation-Id + X-Confirm-Token 调 /v1/compare"
            ),
        }

    @app.post("/v1/compare/confirmation/{confirmation_id}/confirm")
    async def confirm_compare_confirmation(
        confirmation_id: str,
        payload: CompareConfirmationConfirmRequest,
        x_runtime_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """第二段：拿发起时下发的 token 二次确认（证明持有凭据，不是"口头确认"）。"""
        _require_internal_token(x_runtime_token)
        _require_accepting_requests()
        try:
            record = confirmation_store.confirm(confirmation_id, payload.token)
        except ConfirmationError as exc:
            logger.warning(
                "compare confirmation confirm denied id=%s code=%s",
                confirmation_id, exc.code,
            )
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        return record.public()

    @app.get("/v1/compare/confirmation/{confirmation_id}")
    async def get_compare_confirmation(
        confirmation_id: str,
        x_runtime_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """可观测性：查看确认凭据状态（不含 token，只含摘要与时间戳）。"""
        _require_internal_token(x_runtime_token)
        record = confirmation_store.get(confirmation_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "CONFIRMATION_NOT_FOUND", "message": "确认记录不存在"},
            )
        return record.public()

    @dataclass
    class _ExecutionEnv:
        """一次执行所需的全部运行期对象（``/v1/execute`` 与 ``/v1/compare`` 共用）。

        抽出来的原因（FR-013）：对比执行必须用**同一份** provider / 工具执行器 /
        工具 Schema / 效果账本，否则「flash vs native」比的是两套不同的工具面，结论
        没有意义；两处各写一遍也必然漂移。
        """

        provider: Any
        factory: RunnerFactory
        run_request: RunRequest
        mcp_client: Any
        context_stats: dict[str, Any]
        dry_run: bool
        #: 入站媒体处理结果（t_fd917460）：回执随 metadata 返回，通道如实回复用户。
        media: Any = None
        #: BLOCKER-1：没有可信只读证据（或证据冲突）的工具名 —— dry_run_summary 里
        #: 必须显式列出，避免"真实执行了却没有任何证据"被悄悄掩盖。
        unverified_tools: frozenset[str] = frozenset()
        #: FA-02：本次冻结配置与 Provider 适配后的逐轮脱敏观察（不包含正文/随机 ID）。
        conversation_snapshot: dict[str, Any] = field(default_factory=dict)
        request_rounds: list[dict[str, Any]] = field(default_factory=list)
        entrypoint: str = "execute"

        async def aclose(self) -> None:
            await self.provider.aclose()
            if self.mcp_client is not None:
                await self.mcp_client.aclose()

    async def _prepare(
        payload: ExecuteRequest, *, trusted_write_authorization: bool = False,
        entrypoint: str = "execute",
    ) -> _ExecutionEnv:
        """构造一次执行所需的运行期对象（``/v1/execute`` / ``/v1/compare`` / 通道共用）。

        ``trusted_write_authorization`` 是**服务端**派生值，**不是**请求体字段：只有
        ``_channel_runner`` 在通道配置显式关闭审批（``ChannelRunContext.approval_disabled``）
        时才传 True。R2 MAJOR-N1：请求体 ``write_authorized=true`` 不再表示任何授权
        （旧实现等于「令牌持有者自证整任务免审批」，与 R1 的 BLOCKER 同效）。
        """
        # MINOR-1（安全）：``approved_tool_calls`` 是「已获人工批准」的声明，绝不能凭
        # 请求体自证。非空时必须带审批状态机签发的凭据（approval_id + HMAC 指纹），
        # 否则直接拒绝 —— 内网令牌泄露/横向移动不再等于「审批闸门形同虚设」。
        # 指纹/凭据校验对「无法规范化」的调用 fail-closed（见 runtime.approvals）。
        # R3 MAJOR-N1（安全）：规范化必须**同时**作用于校验与执行两侧。旧实现只把别名
        # 归一用在指纹计算上，执行端仍按原始键名取值 → ``args`` 别名「校验通过、以空
        # 参数真实写」，``tool_call_id`` 别名让幂等键漂移成 ``approved-N`` → 同一审批单
        # + 同一凭据可重复真实写。这里一次性把它规范化成 ``{name, call_id, arguments}``，
        # 下游（审批范围/重放/MCP 写审批判定）只看到这一份规范形态。
        approved_calls: list[dict[str, Any]] = []
        if payload.approved_tool_calls:
            try:
                approved_calls = canonical_calls(payload.approved_tool_calls)
            except CallFingerprintError as exc:
                logger.warning(
                    "approved_tool_calls rejected: not canonicalizable approval_id=%s error=%s",
                    payload.approval_id or "-",
                    exc,
                )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "APPROVAL_CREDENTIAL_INVALID: approved_tool_calls 无法规范化"
                        "（别名冲突/参数类型不可信），按未批准处理"
                    ),
                )
        if approved_calls:
            if not verify_approval_credential(
                payload.approval_id, approved_calls, payload.approval_credential
            ):
                logger.warning(
                    "approved_tool_calls rejected: invalid approval credential approval_id=%s tools=%s",
                    payload.approval_id or "-",
                    [str(item.get("name") or "") for item in approved_calls],
                )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "APPROVAL_CREDENTIAL_INVALID: approved_tool_calls 必须绑定有效审批单"
                        "（approval_id + approval_credential），不接受请求体自证的「已批准调用」"
                    ),
                )
        elif payload.write_authorized:
            # MAJOR-N1：请求体单字段不得授予「整任务免审批」。这里只记日志并**忽略**，
            # 让写工具照常走风险级闸门（挂起 → 人工批准 → 凭据重放），不产生免审写。
            logger.warning(
                "ignoring request-body write_authorized=true without approval credential "
                "(server-derived authorization only; write tools stay gated)"
            )
        # 整体免审批：仅服务端上下文（通道显式关闭审批）或 Dry Run（见各处 `or payload.dry_run`）。
        overall_write_authorization = bool(trusted_write_authorization)
        config = runtime_store.effective_config() or {}
        applied_entry = runtime_store.applied or {}
        config_version_id = (
            applied_entry.get("version_id") if applied_entry.get("body") == config
            else runtime_store.last_good_version_id()
        )
        provider_conf = config.get("provider") or {}
        # Provider 的实际端点/模型与 system_prompt 里的自述行同源（换模型只改配置）。
        identity = resolve_provider_identity(provider_conf)
        base_url = identity["base_url"]
        model = identity["model"]
        runner_conf = config.get("runner") or {}
        # A-08：按供应商适配 thinking/额外参数；非法透传在构造期即失败
        from runtime.compat.vendor_adapter import VendorAdapter

        adapter = VendorAdapter.from_config(provider_conf)
        # DEF-PV001-01：密钥解析口径与测试中心（L1~L4）**完全一致**——
        # api_key_ref → 密钥管理取值（Console 设备身份）→ Bearer；无引用时回落
        # FA_PROVIDER_API_KEY。两条路径共用 ``resolve_provider_api_key``，不再分叉。
        # 集成裁决（lead 合并 t_2662a663）：主 Provider 采 PV-001 统一口径（更新、
        # R2 security 0、21/21 复测验证）；媒体 M2 的 vision 密钥隔离在 _vision_provider
        # 独立保留（自动合并），不在此分叉。
        secret_lookup = (
            control_client.secret_resolver.resolve if control_client is not None else None
        )
        api_key, key_source = await resolve_provider_api_key(
            provider_conf, secret_lookup=secret_lookup
        )
        # M2（fail-closed，媒体 R1 第 3 条验收）：配置里**显式声明**了 ``api_key_ref``
        # 却一个字节都没解析出来（既没有密钥管理取值，也没有可回落的环境变量）时，绝不
        # 拿空密钥去出网 —— 那是「静默降级成无认证调用」。直接 400 让运维先补密钥。
        declared_ref = provider_api_key_ref(provider_conf)
        if declared_ref and key_source == SOURCE_NONE:
            logger.warning(
                "provider api_key_ref unresolved -> fail-closed ref=%s", declared_ref
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "SECRET_REF_UNRESOLVED",
                    "ref": declared_ref,
                    "message": (
                        f"主模型 api_key_ref {declared_ref} 未被解析出密钥"
                        "（Console 未注入 / 密钥不存在），已按 fail-closed 拒绝执行"
                    ),
                },
            )
        logger.debug(
            "provider api key source=%s ref=%s", key_source, provider_api_key_ref(provider_conf)
        )
        provider = OpenAICompatibleProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_seconds=payload.timeout_seconds,
            vendor=adapter.vendor,
            enable_thinking=adapter.enable_thinking,
            reasoning_effort=adapter.reasoning_effort,
            extra_params=adapter.extra_params,
        )
        recording_provider = RecordingProvider(provider)
        # 工具 Schema：请求体条目按**严格布尔 + fail-closed** 判级（无声明 → privileged）。
        specs = [
            spec
            for spec in (_payload_tool_spec(item) for item in payload.tools if isinstance(item, Mapping))
            if spec is not None
        ]
        # 内置本地工具（t_a7e0a397）：与 MCP 工具共用同一套风险级审批闸门。
        # ``local_exec`` 为 privileged，进入 Schema 后每次调用都会在执行前挂起审批；
        # ``tools.local_exec=false`` 时既不下发也不执行（管理员开关）。
        builtin_tools = _local_tools(
            config,
            audit_context={
                "runtime_id": _runtime_id(),
                "session_key": payload.session_key,
                "approval_id": payload.approval_id,
            },
        )
        builtin_specs = [tool.to_spec() for tool in builtin_tools]
        # MAJOR-1（风险级服务端权威）：内置工具的风险级由**运行时注册表**定义，
        # /v1/execute 调用方的工具声明只能升不能降。旧实现里 ``known`` 命中的内置
        # spec 会被直接丢弃，payload 声明于是既换掉了 schema（可以把参数描述改成
        # 「只读」引导模型）也可能把 risk_level 抹成 read_only → 实测免审批执行
        # 任意命令（审查报告 P3.2）。现在：
        #   1. 同名 payload 声明被**内置定义**整体替换（schema/描述以内置为准）；
        #   2. 风险级取 ``max(内置, 调用方声明)`` —— 降级尝试记 WARN，不生效。
        declared_by_name = {spec.name: spec for spec in specs} if builtin_specs else {}
        builtin_risk_floor: dict[str, str] = {}
        if builtin_specs:
            builtin_names = {spec.name for spec in builtin_specs}
            specs = [spec for spec in specs if spec.name not in builtin_names]
            authoritative: list[Any] = []
            for builtin_spec in builtin_specs:
                floor = builtin_spec.effective_risk_level
                declared = declared_by_name.get(builtin_spec.name)
                level = floor
                if declared is not None:
                    declared_level = declared.effective_risk_level
                    if RISK_ORDER.get(declared_level, 0) > RISK_ORDER.get(floor, 0):
                        level = declared_level
                    elif RISK_ORDER.get(declared_level, 0) < RISK_ORDER.get(floor, 0):
                        logger.warning(
                            "builtin tool %s risk downgrade attempted by caller (%s -> %s), "
                            "keeping runtime authoritative level %s",
                            builtin_spec.name, floor, declared_level, floor,
                        )
                builtin_risk_floor[builtin_spec.name] = level
                authoritative.append(replace(builtin_spec, risk_level=level))
            specs = specs + authoritative
        # BLOCKER-1（DryRun）：写/只读判定必须同时看「调用方声明 + MCP 注解 + 内置工具」。
        # 只把 ``read_only`` 显式声明或 ``risk_level`` 当成声明证据；两者都没有的工具
        # 在判定里是「不知道」（不是"只读"），后续按写处理（fail-closed）。
        declared_read_only: dict[str, bool | None] = {}
        for item in payload.tools:
            name = str(item.get("name") or "")
            if not name:
                continue
            if "read_only" in item:
                declared_read_only[name] = bool(item.get("read_only"))
                continue
            risk = str(item.get("risk_level") or "").strip().lower()
            if risk in {"business_write", "privileged"}:
                declared_read_only[name] = False
            elif risk:
                declared_read_only[name] = True
            else:
                declared_read_only[name] = None
        # Session 恢复 / ``/new`` 重置（ME-002）
        messages: list[dict[str, Any]] = [dict(m) for m in payload.messages]
        if payload.session_key:
            last_content = str(messages[-1].get("content") or "")
            if is_reset_command(last_content):
                runtime_store.reset_session(payload.session_key)
                messages = [messages[-1]]
            else:
                history = runtime_store.session_messages(payload.session_key)
                history = merge_session_messages(messages, history)
                messages = history
        # Context Budget 16K/32K（ME-006）
        # t_f9c88ee8：配置里允许「整数或带 K/M 单位的字符串」，读取侧统一容错成 int
        # （Console 落库已归一，这里兜住历史数据/手工写入的字符串）。
        window = (
            payload.context_window
            or coerce_token_limit(provider_conf.get("context_window"), 32768)
        )
        budget = ContextBudget.for_window(window)
        # 人类指令 t_e8b3677c 第 3 点：Profile 拼装结果随 ExecuteRequest 下发为 system 消息。
        budget = _budget_with_system_prompt(budget, payload.system_prompt)
        # MAJOR-M3：图片注入**先**算计划（张数/单张/单请求总字节/上下文 token 估算），
        # token 估算作为固定占用写进 ContextBudget，然后才 fit_context —— 图片不再
        # 游离于预算之外（旧实现是 fit 之后才读图，1024 token 窗口也能塞 2.67MiB）。
        workspace_root = resolve_workspace_root(root)
        attachments, attachment_errors = (
            parse_attachments(payload.attachments, workspace=workspace_root)
            if payload.attachments
            else ([], [])
        )
        vision = resolve_vision_route(provider_conf, config.get("providers") or [])
        media_plan = plan_media_images(attachments, vision, budget=budget)
        if media_plan.tokens:
            budget = replace(budget, media_tokens=media_plan.tokens)
        # MAJOR-N2：这里开始的 ``specs`` 是**裁剪前**的全量工具定义 —— 权威风险注册表
        # 与 pinned 工具名单都从它派生，因此预算只影响「模型可见 Schema」。
        untrimmed_specs = list(specs)
        pinned_tool_names = [
            spec.name
            for spec in builtin_specs
            if spec.effective_risk_level == RISK_PRIVILEGED
        ]
        fitted = fit_conversation_context(
            messages, budget=budget, system_prompt=payload.system_prompt,
            tools=[spec.to_openai() for spec in specs],
            pinned_tool_names=pinned_tool_names,
        )
        allowed_names = {item["function"]["name"] for item in fitted.tools}
        specs = [spec for spec in specs if spec.name in allowed_names]
        # t_fd917460：入站附件 → 模型上下文（图片多模态 / 双 provider 视觉预解析 /
        # 不支持视觉时如实回执）。附件路径只能是工作区内的相对路径。
        media = await prepare_media_input(
            payload=payload,
            config=config,
            provider_conf=provider_conf,
            messages=fitted.messages,
            workspace_root=workspace_root,
            attachments=attachments,
            errors=attachment_errors,
            vision=vision,
            plan=media_plan,
            # M2（dual provider）：视觉端点的 ``api_key_ref`` 由 **Runtime 落盘的密钥表**
            # 解析（Console CONFIG_FETCH → 0600 落盘）。主 Provider 用的是异步 resolver，
            # 两者口径不同：把 callable 塞进同步查表会让视觉路由永远解析不到密钥 →
            # 静默退化成「只发文字描述」（实测双 provider 视觉端点 0 请求）。
            secret_lookup=runtime_store.secret_values(),
        )
        # M-01：生产路径接入真实 MCP 只读工具（旧实现是空 MappingToolExecutor({})，
        # 任何工具调用都只能拿到 TOOL_NOT_FOUND）；M-02：allowed 的 None/[] 严格区分。
        # AUD-001：``write_approval=True`` 只在「本次执行已获写授权」时下发 —— MCP 侧的
        # 写审批头是第二层防线，未批准的执行即使闸门失效也不会产生副作用。
        # FR-013：Dry Run 绝不下发写审批头（否则 MCP 侧会真的执行写）。
        mcp_client, mcp_executor, discovered, _annotated_write_names = await build_mcp_executor(
            mcp_url=resolve_mcp_url(),
            timeout_seconds=payload.timeout_seconds,
            requested_tools={spec.name for spec in specs} or None,
            # MAJOR-N1：写审批头只来自**服务端**授权（通道关闭审批）或**已校验凭据**的
            # 审批单范围重放；请求体的 ``write_authorized`` 不再驱动这一层防线。
            write_approval=bool(
                (overall_write_authorization or approved_calls) and not payload.dry_run
            ),
        )
        # BLOCKER-1（安全）：写/只读判定 = 「MCP 注解 ∪ 调用方声明 ∪ 内置工具」的
        # fail-closed 合成 —— 任一来源说写、注解与声明冲突、或压根没有只读证据的
        # 工具，一律按写处理（Dry Run 下 mock、未授权时不下发、风险级至少业务写）。
        # 旧实现只取 MCP 注解算写集合，亲跑复现过「MCP 谎报只读 + 调用方声明写 →
        # Dry Run 真的写了业务系统，还报 side_effects=suppressed」。
        semantics = classify_tool_semantics(
            declared=declared_read_only,
            discovered=discovered,
            builtin=builtin_specs,
            scope={spec.name for spec in specs},
        )
        write_names = set(semantics.write)
        unverified_names = set(semantics.unverified)
        protected_names = write_names | unverified_names
        # 写工具是否允许进入 Schema/执行器：环境开关（运维显式授权）或调用方声明
        # （通道自带审批状态机）。两者都没有 → 写工具既不下发也不允许执行。
        # Dry Run 例外：写工具要进 Schema 才能让模型「计划写入」被看见，但执行端
        # 会由 DryRunToolExecutor 拦成 mock（不出网、无副作用）。
        write_enabled = write_tools_allowed() or payload.write_enabled or payload.dry_run
        schema_dropped = {
            str(name): "schema_budget"
            for name in fitted.stats.get("dropped_tool_names") or []
        }
        pre_write_specs = list(specs)
        if not write_enabled and protected_names:
            # 未授权的写面（含"无可信只读证据"的工具）整体不下发：没有证据就是
            # 不能执行，而不是"默认只读"。
            specs = [spec for spec in specs if spec.name not in protected_names]
        # 内置写工具同样受「未授权不下发」约束（缺省 fail-closed）。
        builtin_write_names = {
            spec.name for spec in builtin_specs if not spec.read_only
        }
        if not write_enabled and builtin_write_names:
            specs = [spec for spec in specs if spec.name not in builtin_write_names]
        if mcp_executor is not None:
            # MCP 路由同样只放行最终 Schema 内的工具：模型点名被剔除/未下发的工具
            # 必须明确 TOOL_NOT_FOUND，不能顺着已知工具表真的出网。
            # 只收「MCP 真发现过 ∩ 最终 Schema」——内置本地工具（非 MCP）不在其中，
            # 否则它会被 MCP executor 当成已知工具真出网，永远不会回落到内置执行器。
            mcp_executor.known_tools = {spec.name for spec in specs} & {
                spec.name for spec in discovered
            }
        # 工具风险级以**服务端事实**为准：MCP 发现结果 + 内置注册表（请求体声明不得降级）。
        # 旧实现 ``risk_by_name.setdefault`` 让请求体 ``tools[]`` 的声明先命中，于是把内置
        # ``local_exec`` 声明成 ``read_only=true`` 即可跳过审批闸门（R2 等效字段绕过）。
        workspace_specs = [*discovered, *builtin_specs]
        specs = _apply_authoritative_risk(specs, workspace_specs)
        risk_by_name: dict[str, str] = {
            spec.name: spec.effective_risk_level for spec in workspace_specs
        }
        for spec in specs:
            risk_by_name.setdefault(spec.name, spec.effective_risk_level)
        # MAJOR-1（技能）：内置工具的风险级是**地板**，MCP 发现/payload 声明都不能把它降低。
        for name, floor in builtin_risk_floor.items():
            current = risk_by_name.get(name, floor)
            if RISK_ORDER.get(current, 0) < RISK_ORDER.get(floor, 0):
                logger.warning(
                    "builtin tool %s risk downgrade from %s to %s ignored",
                    name, floor, current,
                )
                risk_by_name[name] = floor
        # BLOCKER-1（DryRun）：受保护/写工具缺证据时 fail-closed 到 business_write。
        for name in protected_names:
            if risk_by_name.get(name) in {None, "read_only"}:
                risk_by_name[name] = "business_write"
        specs = [
            replace(spec, risk_level=risk_by_name.get(spec.name, spec.effective_risk_level))
            for spec in specs
        ]
        # MAJOR-N2（security）：**服务端权威风险注册表**，从裁剪前的全量工具定义 +
        # MCP 存储 risk_level + 内置工具表构造，**不受上下文预算裁剪影响**。审批门控
        # 只看它（``RunRequest.tool_risk_registry``）：Schema 被预算裁掉不会让
        # privileged 工具降级免审；注册表里没有的工具由 Runner fail-closed 到 privileged。
        tool_risk_registry: dict[str, str] = {
            spec.name: spec.effective_risk_level for spec in untrimmed_specs
        }
        for name, level in risk_by_name.items():
            levels = [
                value for value in (tool_risk_registry.get(name), level) if value
            ]
            tool_risk_registry[name] = highest_risk(levels) if levels else level
        # 功能面的如实可见性（INFO-5）：被预算裁掉的审批级工具记一条 WARN
        # （审批门控已由注册表兜住，这里只是让「能力静默消失」可被运维发现）。
        for dropped_name in fitted.stats.get("dropped_tool_names") or []:
            dropped_level = tool_risk_registry.get(dropped_name)
            if dropped_level in (RISK_PRIVILEGED, RISK_BUSINESS_WRITE):
                logger.warning(
                    "tool schema dropped by context budget: name=%s risk_level=%s "
                    "(approval gating still uses authoritative risk registry)",
                    dropped_name, dropped_level,
                )
        builtin_executor = LocalToolExecutor(builtin_tools) if builtin_tools else None
        tool_executor = build_tool_executor(
            mcp_executor=mcp_executor,
            extra_executors=[builtin_executor] if builtin_executor is not None else [],
            # N1（R2 MINOR）：效果账本的写集合 = ``blocked``（写 ∪ 无证据），与
            # Dry Run 的 mock 面 / Schema 剔除面 / 风险级审批**同一口径**。
            # 旧实现只传 ``write_names``，于是"判为写却不记账"：unverified 工具
            # （例如 MCP 不给注解的业务写）可以同参数连写两次（FR-012 失效）。
            # Dry Run 下写调用在更外层的 DryRunToolExecutor 就被 mock 掉了，
            # 到不了账本，所以这里不需要（也不应该）清空集合。
            write_tools=protected_names,
            state_dir=runtime_store.root,
            effect_timeout_seconds=payload.timeout_seconds,
            # MAJOR-2：账本键含会话（键 = 工具 + 规范化参数哈希 + 会话）。
            session_key=payload.session_key,
            # N6：去重口径可显式声明（参数子集 / 关闭合并），默认与现状一致。
            idempotency_fields={
                spec.name: spec.idempotency_fields
                for spec in specs
                if spec.idempotency_fields is not None
            },
            no_dedupe_tools={spec.name for spec in specs if not spec.dedupe},
        )
        if payload.dry_run:
            # 只读白名单由语义判定给出：不在里面的调用（写/冲突/未知）一律 mock。
            tool_executor = DryRunToolExecutor(
                tool_executor,
                read_tools=set(semantics.read_only) & {spec.name for spec in specs},
                unverified_tools=unverified_names,
            )
        factory = RunnerFactory(
            provider=recording_provider,
            tool_executor=tool_executor,
            selector=ToolSelector(
                read_only_only=not write_enabled,
                denied=resolve_denied_tools(config),
                authorized=resolve_authorized_tools(config),
                # UI-12：可见工具上限来自配置（0 = 不向模型暴露工具），不再硬编码 16。
                max_tools=visible_tools_limit(runner_conf),
            ),
            engine=runner_conf.get("engine") or os.environ.get("FA_RUNNER_MODE", "flash"),
            # AUD-001/003：风险级驱动审批（业务写/高危工具执行前挂起）。
            # MAJOR-1：授权**分两种**——
            #   * 整体免审批只来自**服务端**上下文（通道显式关闭审批，由
            #     ``trusted_write_authorization`` 传入）或 Dry Run；
            #   * 批准后的重放是**有界范围**：只放行审批单列出的那次调用
            #     （``authorized_calls`` = 已校验凭据的 ``approved_tool_calls``）。任务
            #     后续请求的未列出工具（含更高风险级）→ 重新挂起续审，绝不整段任务放行。
            # MAJOR-N1：请求体的 ``write_authorized`` **不参与**这里的判定（旧实现让它
            # 单字段直通 business_write/privileged，与 R1 BLOCKER 同效）。
            # t_a7e0a397：privileged（local_exec）**不因通道关闭审批而直通**，也不因
            # 「本任务批准过一次」而直通 —— 审批粒度精确到 call_id + 内容指纹：只有
            # ``approved_tool_calls`` 里那些调用本身才免于再次挂起，同一次执行里模型
            # 继续发出的新调用会重新 pending。DryRun 例外（写被 mock）。
            # R2 MAJOR-N1：凭据绑定**内容**（工具名 + 规范化参数指纹，服务端现算）——
            # 复用已批准的 call_id 换参数 = 未批准，必须重新 pending。
            # FR-013：Dry Run 没有真实写入可审批 —— 写工具被 mock，挂起只会挡住
            # 「计划中的调用」，让 Dry Run 失去意义。
            # R4：``authorized_calls`` 用**已规范化**的审批单条目（校验与执行同一口径）；
            # 一次性消费与「call_id 换参重新挂起」由策略层负责。
            # t_ad5ccbad（v1.3.5）：管理员给 local_exec 显式打开 ``auto_approve`` 时，
            # 该工具调用跳过审批挂起（仍走审计，落 ``auto_approved=true``）。集合只由
            # **服务端生效配置**派生，请求体无法声明；其它 privileged 工具不在集合内。
            approval_policy=ToolApprovalPolicy(
                write_authorized=bool(overall_write_authorization or payload.dry_run),
                authorized_calls=(
                    [] if payload.dry_run else list(approved_calls)
                ),
                dry_run=bool(payload.dry_run),
                auto_approve_tools=(
                    {LOCAL_EXEC_TOOL_NAME} if local_exec_auto_approve(config) else set()
                ),
            ),
        )
        run_request = build_run_request(
            # 附件已由 prepare_media_input 注入/改写进 messages。
            messages=media.messages,
            mode=payload.mode,
            tool_specs=specs,
            max_model_calls=payload.max_model_calls,
            max_tool_rounds=payload.max_tool_rounds,
            runner_config=runner_conf,
            provider_config=provider_conf,
            session_key=payload.session_key,
            timeout_seconds=payload.timeout_seconds,
            approved_tool_calls=approved_calls,
            write_authorized=bool(
                overall_write_authorization or approved_calls or payload.dry_run
            ),
            # 审批门控用裁剪前的权威风险注册表。
            tool_risk_registry=tool_risk_registry,
        )
        effective_policy = resolve_policy(
            run_request.mode, max_model_calls=run_request.max_model_calls,
            max_tool_rounds=run_request.max_tool_rounds,
            max_recovery_calls=run_request.max_recovery_calls,
        )
        recording_provider.effective_budget = {
            "max_model_calls": effective_policy.max_model_calls,
            "max_tool_rounds": effective_policy.max_tool_rounds,
            "max_recovery_calls": effective_policy.max_recovery_calls,
        }
        effective_engine = runner_conf.get("engine") or os.environ.get("FA_RUNNER_MODE", "flash")
        conversation_snapshot = snapshot_configuration(
            config=config, entrypoint=entrypoint, engine=effective_engine,
            adaptation=recording_provider.last_adaptation,
            resolved_provider={"base_url": base_url, "model": model, "vendor": adapter.vendor,
                               "enable_thinking": adapter.enable_thinking,
                               "reasoning_effort": adapter.reasoning_effort},
            timeout_seconds=payload.timeout_seconds, context_window=window,
            effective_runner={
                "mode": run_request.mode.value,
                "max_model_calls": effective_policy.max_model_calls,
                "max_tool_rounds": effective_policy.max_tool_rounds,
                "max_recovery_calls": effective_policy.max_recovery_calls,
            },
        )
        conversation_snapshot["generation"]["max_tokens"] = run_request.max_tokens
        conversation_snapshot["generation"]["temperature"] = run_request.temperature
        conversation_snapshot["version_id"] = config_version_id
        assert factory.selector is not None
        projected_specs = factory.selector.explain(specs)
        policy_excluded = {spec.name: "write_policy" for spec in pre_write_specs
                           if spec.name not in {item.name for item in specs}}
        policy_excluded.update(projected_specs.excluded)
        catalog_summary = tool_catalog_summary(
            {"discovered": len(discovered), "builtin": len(builtin_specs),
             "pre_policy": len(untrimmed_specs), "policy_excluded": policy_excluded,
             "schema_dropped": schema_dropped},
            authorized=(None if resolve_authorized_tools(config) is None
                        else sorted(resolve_authorized_tools(config) or [])),
            denied=sorted(resolve_denied_tools(config)),
            max_visible_tools=visible_tools_limit(runner_conf),
        )
        run_request.metadata["conversation"] = {
            "config_snapshot_id": config_snapshot_id(conversation_snapshot),
            "context": dict(fitted.stats), "entrypoint": entrypoint,
            "profile": profile_summary(payload.system_prompt),
            "visible_tool_names": [spec.name for spec in projected_specs.specs],
            "tool_catalog": catalog_summary,
        }
        return _ExecutionEnv(
            provider=provider,
            factory=factory,
            run_request=run_request,
            mcp_client=mcp_client,
            context_stats=dict(fitted.stats),
            dry_run=bool(payload.dry_run),
            media=media,
            unverified_tools=frozenset(unverified_names),
            conversation_snapshot=conversation_snapshot,
            request_rounds=recording_provider.rounds,
            entrypoint=entrypoint,
        )

    async def _execute(
        payload: ExecuteRequest, *, trusted_write_authorization: bool = False,
        entrypoint: str = "execute",
    ) -> dict[str, Any]:
        # ``trusted_write_authorization`` 只能由服务端代码（``_channel_runner``）传入，
        # HTTP 入口永远是默认 False —— 请求体无法自证「整任务免审批」（R2 MAJOR-N1）。
        env = await _prepare(
            payload, trusted_write_authorization=trusted_write_authorization,
            entrypoint=entrypoint,
        )
        try:
            result = await env.factory.run(env.run_request)
        except Exception:
            # N-11：运行期异常（端点不可达/鉴权失败等）也计入健康信号，
            # 连续失败达阈值即把当前 applied 版本标记为异常并回退 last_good。
            runtime_store.note_execution_result(success=False)
            raise
        finally:
            await env.aclose()
        result.metadata["context"] = env.context_stats
        result.metadata["vendor_adaptation"] = env.provider.last_adaptation
        # FA-02：冻结配置不因运行期发布新配置而改变；回退事实在运行结束后补齐。
        env.conversation_snapshot["adaptation"] = dict(env.provider.last_adaptation)
        env.conversation_snapshot["engine_actual"] = result.engine
        if result.metadata.get("fallback_from"):
            env.conversation_snapshot["fallback_reason"] = result.metadata.get("fallback_reason")
        snapshot_id = config_snapshot_id(env.conversation_snapshot)
        env.run_request.metadata.setdefault("conversation", {})["config_snapshot_id"] = snapshot_id
        result.metadata["conversation"] = {
            "config_snapshot": env.conversation_snapshot,
            "config_snapshot_id": snapshot_id,
            "request_rounds": list(env.request_rounds),
            "entrypoint": env.entrypoint,
            "context": dict(env.run_request.metadata.get("conversation") or {}),
        }
        # t_fd917460：附件的处理结果（回执/注入形态）随结果返回，通道据此如实回复用户。
        result.metadata["media"] = env.media.as_dict() if env.media is not None else {}
        if payload.business_assertion is not None:
            result.metadata["business_assertion"] = payload.business_assertion
        if env.dry_run:
            # FR-013/G-16：Dry Run 必须在执行记录里可辨，否则会被当成一次真实执行。
            result.metadata[DRY_RUN_FLAG] = True
            result.metadata["dry_run_summary"] = summarize_tool_results(
                result.tool_results, unverified_tools=env.unverified_tools
            )
        trace = result.trace
        # MAJOR-2：审批**挂起**是正常业务流（等人确认），不是执行失败。
        # 旧实现把 ``succeeded=False`` 一律计入 N-11 连续失败，3 次挂起就把当前配置
        # 版本判为不健康并回退上一版（连带把工具权限/通道配置退回去，pending 审批
        # 反而做不完）。现在挂起单独成一种 outcome：不碰失败计数、不污染失败率。
        suspended = result.stop_reason is StopReason.APPROVAL_REQUIRED or result.approval_required
        runtime_store.record_execution(
            model_calls=trace.model_calls,
            tool_rounds=trace.tool_rounds,
            ttft_ms=trace.ttft_ms,
            ttfv_ms=trace.ttfv_ms,
            total_ms=trace.total_ms,
            success=result.succeeded,
            recovery_calls=trace.recovery_calls,
            dry_run=env.dry_run,
            suspended=suspended,
        )
        # N-11：把执行结果作为显式健康信号（成功清零、连续失败标记 unhealthy）。
        unhealthy_code = runtime_store.note_execution_result(
            success=result.succeeded, suspended=suspended
        )
        if unhealthy_code:
            logger.warning(
                "config version %s marked unhealthy after %d consecutive failures (%s)",
                runtime_store.applied_version_id(),
                runtime_store.execution_failure_streak,
                unhealthy_code,
            )
        if payload.session_key and result.succeeded:
            # BUG-R3-001 MINOR-01：**只有成功**才落 user 轮。失败尝试（Provider 故障等）
            # 既没有 assistant 回复也没有业务结果，落盘只会制造「没人回答的 user 轮」，
            # 重试时 history + messages[-1:] 会把同一指令注入两次（实测 roles=[user,user]）。
            # 失败原因由 ApprovalStore 的 failed 标记/审计承载，会话历史只保留真实对话。
            runtime_store.append_session_turn(
                payload.session_key,
                [
                    *payload.messages[-1:],
                    {"role": "assistant", "content": result.final_content or ""},
                ],
            )
        serialized = result.as_dict()
        if serialized["task_reason"] in {
            "execution_incomplete", "effect_outcome_unknown", "execution_outcome_unknown"
        }:
            from runtime.task_result import inspect_execution_records
            serialized["reconciliation"] = inspect_execution_records(runtime_store.root)
            serialized["reconciliation"]["automatic_write_retry"] = False
        return serialized

    async def _compare(
        payload: CompareRequest,
        *,
        confirmation_id: str | None = None,
        confirmation_token: str | None = None,
    ) -> Comparison:
        """对比执行：同一份执行环境，逐引擎各跑一次（FR-013）。

        MAJOR-3：``dry_run=false`` 是**真实写**，同一任务跑两个引擎就是两笔业务写。
        默认 ``dry_run=true`` 只是"安全方向"，不是护栏 —— 所以非 Dry Run 必须先过
        三段式确认闸（发起 → 二次确认 → 带凭据执行，一次性消费）；缺凭据 403。
        """
        engines = normalize_engines(payload.engines)
        real_write = not payload.dry_run
        reserved_id: str | None = None
        if real_write:
            if not confirmation_id or not confirmation_token:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "CONFIRMATION_REQUIRED",
                        "message": (
                            "dry_run=false 的对比会产生真实写（多引擎各一次），必须持有二次确认凭据："
                            "POST /v1/compare/confirmation → /confirm → 带 "
                            "X-Confirmation-Id + X-Confirm-Token 重试"
                        ),
                    },
                )
            try:
                # N2：执行前**预留**而不是直接消费 —— 失败可释放重试，成功才提交。
                record = confirmation_store.reserve(
                    confirmation_id,
                    confirmation_token,
                    action=ACTION_COMPARE_REAL_WRITE,
                    intent=compare_intent(payload, engines=engines),
                )
            except ConfirmationError as exc:
                logger.warning(
                    "compare denied by confirmation gate id=%s code=%s",
                    confirmation_id, exc.code,
                )
                raise HTTPException(
                    status_code=exc.status_code,
                    detail={"code": exc.code, "message": exc.message},
                ) from exc
            reserved_id = record.id
        env = await _prepare(payload)
        try:
            comparison = await compare_engines(
                env.factory,
                env.run_request,
                engines=engines,
                dry_run=env.dry_run,
                real_write_confirmed=False,
            )
        except Exception:
            if reserved_id is not None:
                confirmation_store.release(reserved_id, reason="执行异常，凭据释放可重试")
            raise
        finally:
            await env.aclose()
        if reserved_id is not None:
            # N2（调和后修正）：判「是否真的写过」不能只看引擎 ``succeeded`` ——
            # 审批单里的调用是在**模型调用之前**重放的（审批=执行），Provider 随后故障
            # 时这一次真实写已经落库（``tool_results`` 里有成功条目、业务系统已变更）。
            # 旧口径只看「引擎成功」，会把「已写」误报成「没写」并**释放**确认凭据，
            # 重试就可能用同一凭据再写一次（真实模型参数会漂移，效果账本不一定兜得住）。
            # 这里以**已成功执行的写调用**为唯一事实源：写过了就提交（一次性生效、
            # 回执如实），一次都没写成才释放可重试。
            wrote = _wrote_real_write(env, comparison)
            if wrote:
                confirmation_store.commit(reserved_id)
                comparison.real_write_confirmed = True
            else:
                confirmation_store.release(
                    reserved_id, reason="没有成功发出的写调用，凭据释放可重试"
                )
                comparison.real_write_confirmed = False
                logger.warning(
                    "compare real write released (no successful write call) id=%s", reserved_id,
                )
        return comparison

    # DEF-008：入站消息 → FlashRunner → 纯文本回复（Session 按 channel|user|chat 隔离）。
    # BUG-R3-001：返回值改成结构化结果 —— 旧实现只取 ``final_content`` 并丢弃
    # ``succeeded``/``user_message``/``error``，Provider 故障时返回空串被通道当成
    # 「执行成功」，审批被误报 executed 且不可重试。现在：
    # - ``/v1/execute`` 的 ``succeeded=false``（Provider 故障/超时/取消/空回复等）→
    #   结构化失败结果，通道侧释放 claim + 标 failed（可再次批准）；
    # - 异常分支同样如实失败（旧实现把「处理失败：X」当成功回复回给用户）。
    async def _channel_runner(
        session_key: str,
        text: str,
        context: ChannelRunContext | list[Any] | None = None,
        attachments: list[Any] | None = None,
    ) -> ChannelRunResult:
        """通道入站 → 真实执行（AUD-001/002/003 工具链审批 + t_fd917460 入站媒体）。

        与旧实现的三处本质差异：

        1. **接工具（AUD-002）**：从生效配置（``tools.allowed/denied`` +
           ``runner.max_visible_tools``）与真实 MCP 工具目录构造 Schema 传给
           ``/v1/execute``（``runtime.channel_tools``）。此前通道 runner 从不传
           ``tools``，生产对话因此永远 0 工具。
        2. **风险级审批（AUD-003）**：不再用文本关键词判断写任务 —— 本次是否挂起由
           执行端按工具 ``risk_level`` 决定；``context.approved_tool_calls`` 是人已批准
           的那批调用，重放时真实执行（AUD-001 闭环）。
        3. **无工具场景兜底**：MCP 不可达/未配置（``tool_payloads`` 为空）时，
           ``is_write_task()`` 关键词启发式仍作为**降级兜底**生效 —— 没有工具可审批，
           但写意图仍需要一个人类确认闸门。这一分支在回执里以
           ``approval_reason="keyword_fallback"`` 如实标注。

        第三条参数兼容两套既有调用约定：``ChannelRunContext``（审批 runner）或
        附件列表（``accepts_media`` 旧三参约定，t_fd917460 之前）。
        """
        if isinstance(context, (list, tuple)):
            attachments = list(context)
            context = None
        config = runtime_store.effective_config() or {}
        # 执行模式取生效配置（多工具任务需要 complex；缺省仍是通道低延迟的 fast_tool）。
        runner_conf = config.get("runner") or {}
        try:
            channel_mode = ExecutionMode(str(runner_conf.get("mode") or "fast_tool"))
        except ValueError:
            channel_mode = ExecutionMode.FAST_TOOL
        context = context or ChannelRunContext()
        write_approval_required = bool(context.write_approval_required)
        approved_calls = [dict(item) for item in (context.approved_tool_calls or [])]
        tool_payloads: list[dict[str, Any]] = []
        # 重放（已批准）时同样要下发工具 Schema：多工具任务在批准后还要继续调用工具，
        # 否则模型第二轮无工具可用 → 任务只完成第一批（WC-006 多工具任务的真实坑）。
        tool_payloads = await build_channel_tool_payloads(
            config,
            extra_specs=[
                tool.to_spec()
                for tool in _local_tools(
                    config,
                    audit_context={
                        "runtime_id": _runtime_id(),
                        "session_key": session_key,
                        "approval_id": str(context.approval_id or ""),
                    },
                )
            ],
            # 写面可达性与执行集**同一判定**（``/v1/execute`` 的 ``write_enabled``）：
            # 环境总开关（运维显式授权）或通道自带审批状态机。写工具默认不下发，
            # 避免「模型看得见、执行端却先剔除」的下发/执行口径分叉。
            write_tools_enabled=write_tools_allowed() or write_approval_required,
        )
        if (
            not tool_payloads
            and not approved_calls
            # 已批准的重放不得再走兜底闸门（否则「批准 → 又挂起」的死循环）
            and not context.approved
            and write_approval_required
            and is_write_task(text)
        ):
            logger.info("channel write approval via keyword fallback (no tool catalog)")
            return ChannelRunResult(
                succeeded=False,
                approval_required=True,
                approval_reason="keyword_fallback",
                user_message=(
                    "该任务涉及写操作，需人工审批；当前未接入可执行的工具，"
                    "批准后仍不会有工具调用。"
                ),
            )
        # t_fd917460：附件 payload（``Attachment.to_payload()`` 或已是 dict）。
        # 通道与 Runtime 各自可能注入，按 (kind, path, sha256) 幂等去重，只注入一份。
        attachment_payloads: list[dict[str, Any]] = []
        seen_attachments: set[tuple[str, str, str]] = set()
        for item in [*(attachments or []), *list(context.attachments or [])]:
            if item is None:
                continue
            payload_value: dict[str, Any] | None = None
            converter = getattr(item, "to_payload", None)
            if callable(converter):
                converted = converter()
                if isinstance(converted, dict):
                    payload_value = converted
            elif isinstance(item, dict):
                payload_value = dict(item)
            if payload_value is None:
                continue
            key = (
                str(payload_value.get("kind") or ""),
                str(payload_value.get("path") or ""),
                str(payload_value.get("sha256") or ""),
            )
            if key in seen_attachments:
                continue
            seen_attachments.add(key)
            attachment_payloads.append(payload_value)
        # 人类指令 t_e8b3677c：企微通道**必须**注入 system_prompt —— Profile（SOUL→AGENTS
        # →Skills）拼装结果 + provider 段生成的模型自述行，缓存于 RuntimeStateStore
        # （启动时从 config.json 恢复、配置收敛时刷新，见 ``channel_system_prompt()``）。
        # MAJOR-1：批准后的重放是**有界授权**（只放行 ``approved_calls`` 列出的调用），
        # 审批范围由 ``approval_policy``（``authorized_calls``）强制收窄；已批准的重放仍
        # 需要 MCP 写审批头（第二层防线），但它由**已校验凭据的审批范围**在 ``_prepare``
        # 内部派生，不再靠请求体字段自证。
        # R2 MAJOR-N1：整体免审批只来自服务端上下文 —— ``context.write_authorized``
        # （= 通道配置显式关闭审批）经**内部参数**传入，不写进请求体（避免同一字段既被
        # 内部使用又可被外部 HTTP 调用方伪造）。已批准的重放走审批单范围（凭据校验）。
        request = ExecuteRequest(
            messages=[{"role": "user", "content": text}],
            mode=channel_mode,
            session_key=session_key,
            system_prompt=runtime_store.channel_system_prompt() or None,
            tools=tool_payloads,
            approved_tool_calls=approved_calls,
            # MINOR-1：审批单号 + 凭据随重放一起下发，Runtime 执行前校验（防自造）。
            approval_id=str(context.approval_id or ""),
            approval_credential=str(context.approval_credential or ""),
            # 通道自带审批状态机：写工具可以进入 Schema（否则「需审批」永远触发不到），
            # 但是否直通由 approval_policy（范围/整体授权）决定。
            write_enabled=write_approval_required,
            attachments=attachment_payloads,
        )
        try:
            result = await _execute(
                request,
                # 服务端派生：通道显式关闭审批才整体免审批（不是请求体字段）。
                trusted_write_authorization=bool(context.write_authorized),
                entrypoint="wecom",
            )
        except Exception as exc:  # noqa: BLE001 - 通道侧必须给出可读失败，不吞异常细节
            logger.warning(
                "channel runner failed error=%s", type(exc).__name__, exc_info=True
            )
            return ChannelRunResult(
                succeeded=False,
                error=f"{type(exc).__name__}",
                user_message="处理失败，本次任务未完成，请稍后重试。",
            )
        run = ChannelRunResult.from_execute_result(result)
        # 视觉不支持等「如实回执」必须回到用户眼前（不许只写日志）。
        receipt = str((result.get("metadata") or {}).get("media", {}).get("receipt") or "").strip()
        if receipt:
            run.reply = f"{receipt}\n\n{run.reply}" if run.reply.strip() else receipt
        return run

    # 通道侧据此判断能否把附件（图片/文件）一并交给 Runtime（见 WeComChannel._invoke_runner）。
    _channel_runner.accepts_media = True  # type: ignore[attr-defined]

    if channel_manager is not None:
        channel_manager.set_runner(_channel_runner, approval_runner=_channel_runner)

    @app.post("/v1/sessions/{session_key}/reset")
    def reset_session(session_key: str) -> dict:
        return runtime_store.reset_session(session_key)

    @app.post("/v1/context:fit")
    def context_fit(payload: ContextFitRequest) -> dict:
        budget = ContextBudget.for_window(payload.context_window)
        fitted = fit_context(
            payload.messages, budget=budget, system_prompt=payload.system_prompt,
            tools=payload.tools,
        )
        return {
            "stats": fitted.stats,
            "message_count": len(fitted.messages),
            "tool_count": len(fitted.tools),
        }

    @app.post("/v1/drain")
    def drain(payload: DrainRequest, x_runtime_token: str | None = Header(default=None)) -> dict:
        _require_internal_token(x_runtime_token)
        app.state.draining = not payload.resume
        return {
            "draining": app.state.draining,
            "inflight": app.state.inflight,
            "shutdown_orphans": app.state.shutdown_orphans,
        }

    return app


app = create_app()
