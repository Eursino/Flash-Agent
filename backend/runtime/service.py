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
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from runtime.approvals import (
    ToolApprovalPolicy,
    describe_risk,
    highest_risk,
    normalize_risk_level,
)
from runtime.comparison import Comparison, ComparisonError, compare_engines, normalize_engines
from runtime.confirmations import (
    ACTION_COMPARE_REAL_WRITE,
    ConfirmationError,
    ConfirmationStore,
)
from runtime.dry_run import DRY_RUN_FLAG, DryRunToolExecutor, summarize_tool_results

from runtime.channel_tools import build_channel_tool_payloads
from runtime.channels.manager import ChannelManager
from runtime.channels.runner_result import ChannelRunContext, ChannelRunResult
from runtime.channels.wecom import is_write_task
from runtime.local_tools import (
    registered_executor,
    registered_tool_specs,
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
    MediaOutcome,
    parse_attachments,
    prepare_model_input,
    resolve_workspace_root,
)
from runtime.provider import OpenAICompatibleProvider
from runtime.runner_factory import RunnerFactory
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
from runtime.types import ExecutionMode, ModelCallRequest, RunRequest, ToolSpec
from shared.protocols.internal_auth import check_internal_token
from shared.protocols.providers import VISION_MODE_DELEGATED, resolve_vision_route
from shared.protocols.runner_policy import visible_tools_limit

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
    max_model_calls: int | None = Field(default=None, ge=1, le=64)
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
    approved_tool_calls: list[dict[str, Any]] = Field(default_factory=list, max_length=16)
    #: 写工具是否可进入 Schema/执行器。默认 False（直接 API 调用保持 fail-closed，
    #: 写工具照旧被剔除）；通道因自带审批状态机而置 True —— 开启≠免审批，
    #: 风险级闸门仍会在执行前挂起（见 ``write_authorized``）。
    write_enabled: bool = False
    #: 本次执行是否已获写授权（批准后重放 / 通道关闭审批）：True 时写工具直通执行，
    #: 且 MCP 请求带 ``X-MCP-Write-Approval``（MCP 侧第二层防线）。
    write_authorized: bool = False
    #: FR-013 Dry Run：写工具以 mock 替代（不出网、无副作用、不进效果账本），
    #: 只读工具照常真实执行；结果 metadata 标记 ``dry_run`` 与实测计数。
    dry_run: bool = False
    # t_fd917460：通道入站附件（图片/文件/语音/视频）。只接受**工作区相对路径**，
    # 在 ``_execute`` 里按工作区 realpath 白名单校验（防任意文件读取）。
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=10)


class CompareRequest(ExecuteRequest):
    """FR-013 对比执行：同一任务分别用 flash / native 跑一遍。

    ``dry_run`` 默认 **True**：对比要跑两次，真实写会被业务系统执行两次（效果账本按
    「工具 + 参数 + 会话」记账，两引擎若发同样参数会被判同一意图而只写一次 —— 但引擎
    之间参数不同/工具不同就会各写一次，所以默认仍是 Dry Run）。

    ``dry_run=false``（真实写）**必须**持有二次确认闸的凭据（审查 MAJOR-3）：
    先 ``POST /v1/compare/confirmation``（同一份 body）拿一次性 token，再
    ``POST /v1/compare/confirmation/{id}/confirm`` 二次确认，最后带
    ``X-Confirmation-Id`` + ``X-Confirm-Token`` 调本接口；缺凭据一律 403。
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
    if not system_prompt:
        return budget
    need = estimate_tokens(system_prompt)
    if need <= budget.system_prompt_tokens:
        return budget
    fixed = need + budget.tool_schema_tokens + budget.output_reserve + budget.min_history_tokens
    if fixed >= budget.total_tokens:
        logger.warning(
            "system_prompt (%d chars ≈ %d tokens) 超出上下文窗口 %d 的剩余空间，"
            "将按默认预算截断；请精简 Profile 或提高 context_window",
            len(system_prompt), need, budget.total_tokens,
        )
        return budget
    return replace(budget, system_prompt_tokens=need)


def _vision_provider(
    vision: dict[str, Any], *, timeout_seconds: float, main_provider: dict[str, Any]
) -> OpenAICompatibleProvider | None:
    """构造「看图专用」Provider（双 provider 组合）；配置不全返回 ``None``。"""
    base_url = str(vision.get("base_url") or "")
    model = str(vision.get("model") or "")
    if not base_url or not model:
        return None
    api_key = (
        os.environ.get("FA_VISION_API_KEY", "")
        or str(main_provider.get("api_key") or "")
        or os.environ.get("FA_PROVIDER_API_KEY", "")
    )
    return OpenAICompatibleProvider(
        base_url=base_url,
        model=model,
        api_key=api_key,
        # 视觉预解析是旁路调用：超时不超过主请求，留出主模型作答的时间。
        timeout_seconds=max(5.0, min(float(timeout_seconds), 60.0)),
    )


async def _describe_with(
    provider: OpenAICompatibleProvider,
    images: list[Any],
    prompt: str,
    workspace: Path,
) -> str:
    """调视觉模型把图片转成文字描述（data:base64 多模态，与主链路同一形态）。"""
    import base64 as _b64

    blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for item in images:
        data = (workspace / item.path).read_bytes()
        blocks.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{item.mime or 'image/png'};base64,"
                           f"{_b64.b64encode(data).decode('ascii')}",
                },
            }
        )
    request = ModelCallRequest(
        messages=[{"role": "user", "content": blocks}],
        temperature=0.0,
        max_tokens=1024,
        stream=False,
    )
    response = await provider.complete(request)
    return str(response.content or "")


async def prepare_media_input(
    *,
    payload: ExecuteRequest,
    config: dict[str, Any],
    provider_conf: dict[str, Any],
    messages: list[dict[str, Any]],
    workspace_root: Path,
) -> MediaOutcome:
    """附件 → 模型请求上下文（原生多模态 / 双 provider / 如实回执）。"""
    if not payload.attachments:
        return MediaOutcome(messages=[dict(message) for message in messages])
    attachments, errors = parse_attachments(payload.attachments, workspace=workspace_root)
    vision = resolve_vision_route(provider_conf, config.get("providers") or [])
    provider: OpenAICompatibleProvider | None = None
    describer = None
    if vision.get("enabled") and vision.get("mode") == VISION_MODE_DELEGATED:
        provider = _vision_provider(
            vision, timeout_seconds=payload.timeout_seconds, main_provider=provider_conf
        )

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
        )
    finally:
        if provider is not None:
            await provider.aclose()
    outcome.mode = str(vision.get("mode") or outcome.mode)
    return outcome


def create_app(
    *,
    store: RuntimeStateStore | None = None,
    client: RuntimeControlClient | None = None,
    state_dir: str | None = None,
    enable_channels: bool = True,
) -> FastAPI:
    root = state_dir or os.environ.get("FA_RUNTIME_STATE_DIR", "./var/runtime")
    runtime_store = store or RuntimeStateStore(root)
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
    channel_manager = (
        ChannelManager(
            runtime_id=_runtime_id(),
            store=runtime_store,
            state_dir=os.path.join(root, "channels"),
        )
        if enable_channels
        else None
    )

    def _capabilities() -> list[str]:
        if control_client is not None:
            base = list(control_client.config.capabilities)
        else:
            base = ["flash", "mcp", "config_two_phase", "telemetry", "fast_runner"]
        base = [item for item in base if item not in CHANNEL_CAPABILITIES]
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

        async def aclose(self) -> None:
            await self.provider.aclose()
            if self.mcp_client is not None:
                await self.mcp_client.aclose()

    async def _prepare(payload: ExecuteRequest) -> _ExecutionEnv:
        config = runtime_store.effective_config() or {}
        provider_conf = config.get("provider") or {}
        # Provider 的实际端点/模型与 system_prompt 里的自述行同源（换模型只改配置）。
        identity = resolve_provider_identity(provider_conf)
        base_url = identity["base_url"]
        model = identity["model"]
        runner_conf = config.get("runner") or {}
        # A-08：按供应商适配 thinking/额外参数；非法透传在构造期即失败
        from runtime.compat.vendor_adapter import VendorAdapter

        adapter = VendorAdapter.from_config(provider_conf)
        provider = OpenAICompatibleProvider(
            base_url=base_url,
            model=model,
            api_key=provider_conf.get("api_key") or os.environ.get("FA_PROVIDER_API_KEY", ""),
            timeout_seconds=payload.timeout_seconds,
            vendor=adapter.vendor,
            enable_thinking=adapter.enable_thinking,
            reasoning_effort=adapter.reasoning_effort,
            extra_params=adapter.extra_params,
        )
        specs = [
            ToolSpec(
                name=item.get("name", ""),
                description=item.get("description", ""),
                parameters=item.get("parameters") or {"type": "object", "properties": {}},
                read_only=bool(item.get("read_only", True)),
                risk_level=normalize_risk_level(
                    item.get("risk_level"), read_only=bool(item.get("read_only", True))
                ),
                # N6：调用方可显式声明「哪几个参数算业务意图」/「该工具不做同参数合并」。
                idempotency_fields=_idempotency_fields(item.get("idempotency_fields")),
                dedupe=bool(item.get("dedupe", True)),
            )
            for item in payload.tools
            if item.get("name")
        ]
        # 内置本地工具（扩展点，当前为空）：与 MCP 工具共用同一套风险级审批闸门。
        # 下一批的 ``local_exec``（privileged）注册后即自动进入 Schema + 审批流程。
        builtin_specs = registered_tool_specs()
        if builtin_specs:
            known = {spec.name for spec in specs}
            specs = specs + [spec for spec in builtin_specs if spec.name not in known]
        # BLOCKER-1：写/只读判定必须同时看「调用方声明 + MCP 注解 + 内置工具」。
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
                # MINOR-01：重试上下文里同一指令只能出现一次（详见函数文档）
                history = drop_trailing_duplicate_user_instruction(history, messages[-1])
                messages = history + messages[-1:]
        # Context Budget 16K/32K（ME-006）
        window = (
            payload.context_window
            or int(provider_conf.get("context_window") or 32768)
        )
        budget = ContextBudget.for_window(window)
        # 人类指令 t_e8b3677c 第 3 点：Profile 拼装结果随 ExecuteRequest 下发为 system 消息。
        budget = _budget_with_system_prompt(budget, payload.system_prompt)
        fitted = fit_context(
            messages, budget=budget, system_prompt=payload.system_prompt,
            tools=[spec.to_openai() for spec in specs],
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
            workspace_root=resolve_workspace_root(root),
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
            write_approval=bool(payload.write_authorized and not payload.dry_run),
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
        if not write_enabled and protected_names:
            # 未授权的写面（含"无可信只读证据"的工具）整体不下发：没有证据就是
            # 不能执行，而不是"默认只读"。
            specs = [spec for spec in specs if spec.name not in protected_names]
        if mcp_executor is not None:
            # MCP 路由同样只放行最终 Schema 内的工具：模型点名被剔除/未下发的工具
            # 必须明确 TOOL_NOT_FOUND，不能顺着已知工具表真的出网。
            # 只收「MCP 真发现过 ∩ 最终 Schema」——内置本地工具（非 MCP）不在其中，
            # 否则它会被 MCP executor 当成已知工具真出网，永远不会回落到内置执行器。
            mcp_executor.known_tools = {spec.name for spec in specs} & {
                spec.name for spec in discovered
            }
        # 工具风险级：MCP 发现结果优先，但语义判定为写/未知的工具**至少**按业务写
        # 审批（旧实现只看 MCP 注解，冲突时会把写工具放成 read_only 绕过审批闸门）。
        risk_by_name: dict[str, str] = {spec.name: spec.effective_risk_level for spec in discovered}
        for spec in specs:
            risk_by_name.setdefault(spec.name, spec.effective_risk_level)
        for name in protected_names:
            if risk_by_name.get(name) in {None, "read_only"}:
                risk_by_name[name] = "business_write"
        specs = [
            replace(spec, risk_level=risk_by_name.get(spec.name, spec.effective_risk_level))
            for spec in specs
        ]
        builtin_executor = registered_executor()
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
            provider=provider,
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
            # 已获写授权（批准后重放 / 通道关闭审批）时直通。
            # FR-013：Dry Run 没有真实写入可审批 —— 写工具被 mock，挂起只会挡住
            # 「计划中的调用」，让 Dry Run 失去意义。
            approval_policy=ToolApprovalPolicy(
                write_authorized=bool(payload.write_authorized or payload.dry_run)
            ),
        )
        run_request = RunRequest(
            # t_fd917460：附件已由 prepare_media_input 注入/改写进 messages
            # （多模态 image_url 或「类型+名称+工作区路径」文字摘要）。
            messages=media.messages,
            mode=payload.mode,
            tool_specs=specs,
            max_model_calls=payload.max_model_calls
            or runner_conf.get("max_model_calls"),
            max_tool_rounds=payload.max_tool_rounds or runner_conf.get("max_tool_rounds"),
            max_recovery_calls=runner_conf.get("max_recovery_calls", 0),
            temperature=float(provider_conf.get("temperature", 0.2)),
            max_tokens=int(provider_conf.get("max_tokens", 1024)),
            session_key=payload.session_key,
            timeout_seconds=payload.timeout_seconds,
            approved_tool_calls=list(payload.approved_tool_calls),
            write_authorized=bool(payload.write_authorized or payload.dry_run),
        )
        return _ExecutionEnv(
            provider=provider,
            factory=factory,
            run_request=run_request,
            mcp_client=mcp_client,
            context_stats=dict(fitted.stats),
            dry_run=bool(payload.dry_run),
            media=media,
            unverified_tools=frozenset(unverified_names),
        )

    async def _execute(payload: ExecuteRequest) -> dict[str, Any]:
        env = await _prepare(payload)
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
        # t_fd917460：附件的处理结果（回执/注入形态）随结果返回，通道据此如实回复用户。
        result.metadata["media"] = env.media.as_dict() if env.media is not None else {}
        if env.dry_run:
            # FR-013/G-16：Dry Run 必须在执行记录里可辨，否则会被当成一次真实执行。
            result.metadata[DRY_RUN_FLAG] = True
            result.metadata["dry_run_summary"] = summarize_tool_results(
                result.tool_results, unverified_tools=env.unverified_tools
            )
        trace = result.trace
        runtime_store.record_execution(
            model_calls=trace.model_calls,
            tool_rounds=trace.tool_rounds,
            ttft_ms=trace.ttft_ms,
            ttfv_ms=trace.ttfv_ms,
            total_ms=trace.total_ms,
            success=result.succeeded,
            recovery_calls=trace.recovery_calls,
            dry_run=env.dry_run,
        )
        # N-11：把执行结果作为显式健康信号（成功清零、连续失败标记 unhealthy）。
        unhealthy_code = runtime_store.note_execution_result(success=result.succeeded)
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
        return result.as_dict()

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
            # N2：只有「至少一个引擎成功发出过写调用」才提交凭据（一次性生效）；
            # 其余情形（全部失败 / 根本没发出写调用）释放凭据可重试，且回执不再
            # 谎称 real_write_confirmed=true —— 一次都没写成不该被标成"已确认真实写"。
            wrote = any(
                outcome.succeeded and outcome.tools_used
                for outcome in comparison.outcomes.values()
            )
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
        tool_payloads = await build_channel_tool_payloads(config)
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
        request = ExecuteRequest(
            messages=[{"role": "user", "content": text}],
            mode=channel_mode,
            session_key=session_key,
            system_prompt=runtime_store.channel_system_prompt() or None,
            tools=tool_payloads,
            approved_tool_calls=approved_calls,
            # 通道自带审批状态机：写工具可以进入 Schema（否则「需审批」永远触发不到），
            # 但是否直通由 write_authorized 决定（批准后 / 通道关闭审批）。
            write_enabled=write_approval_required,
            write_authorized=context.write_authorized,
            attachments=attachment_payloads,
        )
        try:
            result = await _execute(request)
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
