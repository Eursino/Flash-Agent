"""通道 runner 结果契约（BUG-R3-001）：执行成功与执行失败必须可区分。

根因：runner 回调过去只返回字符串，通道侧拿不到「这次执行到底成功没有」。
Provider 故障时 ``runtime/service.py::_channel_runner`` 只取 ``final_content``
（故障时为 ``None`` → 空串），``WeComChannel.approve()`` 于是把空串当正常回复
记成 ``executed``：审批状态失真（WC-006「状态如实」被破坏）、用户收不到任何
回复（投递报 ``MESSAGE_TEXT_REQUIRED``）、再批准返回 ``already_executed`` 而
真实业务写从未发生，也没有重试入口。

本模块把「是否成功」变成显式字段：

- ``succeeded=True``：``reply`` 是给用户的正常回复；
- ``succeeded=False``：``notice`` 是**如实告知用户**的失败提示（优先取 Runtime
  的 ``user_message``，如「模型服务暂时不可用，本次执行未完成。」），调用方必须
  走失败路径（审批释放 claim + 派生状态 ``failed``，可再次批准重试），绝不能
  记成「已执行」。

为兼容既有的字符串 runner（测试注入与第三方适配器），
:func:`normalize_runner_result` 把 ``str``/``None`` 视为成功、原样返回；只有结构化
结果才能表达失败。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Mapping

#: 兜底失败提示：Provider/Runner 都没给出 ``user_message`` 时使用（绝不回空串）。
DEFAULT_FAILURE_NOTICE = "执行失败，本次任务未完成，请稍后重试。"

#: 本批工具调用存在 ``is_error=true`` 时的稳定错误码（P1-1）：审批必须派生
#: ``failed``（释放领取权 + 可重试），而不是把「模型仍能收尾」当成执行成功。
TOOL_CALL_FAILED = "TOOL_CALL_FAILED"

#: 工具回执既没给 ``error_code`` 也没给原因时的兜底错误码（回执仍要可判定）。
DEFAULT_TOOL_FAILURE_ERROR = "TOOL_CALL_ERROR"

_CONVERSATION_SECRET_KEYS = frozenset({
    "api_key", "api_key_ref", "authorization", "password", "secret", "token",
})
_CONVERSATION_BODY_KEYS = frozenset({
    "arguments", "body", "content", "messages", "raw_arguments", "text",
})
_CONVERSATION_CALL_ID_KEYS = frozenset({
    "call_id", "executed_call_ids", "tool_call_id", "tool_call_ids", "tool_result_refs",
})


def _redacted_conversation(value: Any) -> Any:
    """Deep-copy conversation evidence while dropping secrets, bodies and real call ids."""
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).lower()
            if normalized in _CONVERSATION_SECRET_KEYS or normalized in _CONVERSATION_BODY_KEYS:
                continue
            if normalized in _CONVERSATION_CALL_ID_KEYS:
                if isinstance(item, list):
                    redacted[str(key)] = ["<call_id>"] * len(item)
                else:
                    redacted[str(key)] = "<call_id>" if item else ""
                continue
            redacted[str(key)] = _redacted_conversation(item)
        return redacted
    if isinstance(value, list):
        return [_redacted_conversation(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redacted_conversation(item) for item in value)
    return deepcopy(value)


@dataclass(slots=True)
class ChannelRunResult:
    """一次通道执行的结果（成功文本 + 是否成功 + 失败提示/原因）。"""

    reply: str = ""
    succeeded: bool = True
    #: Runtime 给出的、可直接展示给用户的失败提示（``RunResult.user_message``）
    user_message: str = ""
    #: 内部错误详情（只进日志/存储失败原因，不对外暴露 Provider 原始报文）
    error: str | None = None
    state: str | None = None
    stop_reason: str | None = None
    #: AUD-001/003：本次执行因「业务写/高危工具」被挂起，需人工审批后才能执行。
    #: 为 True 时 ``pending_tool_calls`` 是待审批的工具调用（call_id + 参数），
    #: 批准后由 Runtime 按原样重放（真实调用 MCP）。
    approval_required: bool = False
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 挂起原因：``risk_level``（工具风险级驱动）或 ``keyword_fallback``
    #: （无工具场景兜底，见 ``runtime.service._channel_runner``）。
    approval_reason: str = ""
    #: MAJOR-3（回执与副作用一致）：本次执行是否**真的**执行过工具调用。
    #: 审批回执必须按「本批 approved_tool_calls 的实际执行结果」判定，不能只看
    #: ``succeeded`` —— 旧实现里批准后命令真实执行了，回执却是 ``failed/executed=false``，
    #: 会诱导运维再批准重试（非幂等命令被重复执行）。
    executed: bool = False
    #: 本批真实执行成功的工具调用条数（回执可核验的量化证据）。
    executed_tools: int = 0
    #: 本批真实执行成功（``is_error=False``）的 call_id 列表：续审时据此在审批单上
    #: 标注「这条已经执行过、批准也不会重复执行」，避免把已执行调用当新调用再批一次。
    executed_call_ids: list[str] = field(default_factory=list)
    #: 执行后续状态：``completed`` / ``incomplete``（已执行但任务未收尾）/ ``failed``。
    run_status: str = ""
    #: 本次执行**真实执行过**的工具调用（MAJOR-1：回执/审批项必须能事后核验
    #: 「批准 A 之后到底执行了什么」，而不是只有一句自然语言回复）。
    executed_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: FA-02：脱敏配置快照 + 按轮记录；仅在生产入口提供时增量出现在 as_dict()。
    conversation: dict[str, Any] | None = None

    @classmethod
    def from_execute_result(cls, result: Mapping[str, Any]) -> "ChannelRunResult":
        """从 ``/v1/execute`` 的返回结构构造（**唯一的字段映射点**）。

        旧实现只取 ``final_content`` 而丢弃 ``succeeded``/``user_message``/``error``，
        导致 Provider 故障被误判成功；这里把所有相关字段一并带出来。
        """
        reply = str(result.get("final_content") or "")
        state = result.get("state")
        stop_reason = result.get("stop_reason")
        user_message = str(result.get("user_message") or "").strip()
        error = result.get("error")
        pending = [
            dict(item) for item in (result.get("pending_tool_calls") or []) if isinstance(item, dict)
        ]
        # MAJOR-3：以真实工具结果为「执行过」的证据（不是以 succeeded 反推）。
        tool_results = [
            item for item in (result.get("tool_results") or []) if isinstance(item, Mapping)
        ]
        # MAJOR-1：逐条工具回执（call_id / 工具名 / 成败 / 错误码）——审批单可事后核验。
        executed_tool_calls = [
            {
                "call_id": str(item.get("call_id") or ""),
                "name": str(item.get("name") or ""),
                "ok": not bool(item.get("is_error")),
                "error_code": item.get("error_code"),
            }
            for item in tool_results
        ]
        executed_tools = sum(1 for item in tool_results if not item.get("is_error"))
        executed = executed_tools > 0
        executed_call_ids = [
            str(item.get("call_id"))
            for item in tool_results
            if not item.get("is_error") and item.get("call_id")
        ]
        metadata = result.get("metadata")
        conversation = metadata.get("conversation") if isinstance(metadata, Mapping) else None
        succeeded = bool(result.get("succeeded"))
        if executed and not succeeded:
            run_status = "incomplete" if str(state or "") == "incomplete" else "failed"
        else:
            run_status = "completed" if succeeded else "failed"
        return cls(
            reply=reply,
            succeeded=succeeded,
            user_message=user_message,
            error=str(error) if error else None,
            state=str(state) if state else None,
            stop_reason=str(stop_reason) if stop_reason else None,
            approval_required=bool(result.get("approval_required")) or bool(pending),
            pending_tool_calls=pending,
            approval_reason="risk_level" if pending else "",
            executed=executed,
            executed_tools=executed_tools,
            executed_call_ids=executed_call_ids,
            run_status=run_status,
            executed_tool_calls=executed_tool_calls,
            conversation=(
                _redacted_conversation(conversation)
                if isinstance(conversation, Mapping) else None
            ),
        )

    @property
    def notice(self) -> str:
        """对外文案：成功取回复；失败取如实提示（绝不返回空串）。"""
        if self.succeeded:
            return self.reply
        notice = (self.user_message or "").strip()
        return notice or DEFAULT_FAILURE_NOTICE

    # ------------------------------------------------------------------
    # P1-1（v1.1.1 F3）：**工具级**成败必须影响审批终态
    # ------------------------------------------------------------------
    #: 本批工具调用存在失败时的稳定错误码（审批派生 ``failed``，可重试）。
    #:
    #: 根因：旧实现的终态只看 ``succeeded``（模型是否收尾）。工具返回
    #: ``is_error=true``（MCP 下线/未注册 → ``TOOL_NOT_FOUND``）时模型仍能给出收尾
    #: 文本，审批于是被记成 ``executed``，企微回执宣称「已批准并真实执行」，
    #: 而业务写从未发生、也没有重试入口。
    tool_failure_code = TOOL_CALL_FAILED

    @property
    def failed_tool_calls(self) -> list[dict[str, Any]]:
        """本批**执行失败**（``is_error=true``）的工具调用（逐条回执，可核验）。"""
        return [dict(item) for item in self.executed_tool_calls if not item.get("ok")]

    @property
    def successful_tool_calls(self) -> list[dict[str, Any]]:
        """本批真实执行成功（``is_error=false``）的工具调用。"""
        return [dict(item) for item in self.executed_tool_calls if item.get("ok")]

    @property
    def all_tool_calls_ok(self) -> bool:
        """本批工具调用是否**全部**成功（没有工具结果时也算成功）。"""
        return not self.failed_tool_calls

    @property
    def tool_failure_notice(self) -> str:
        """失败工具的如实回执（工具名 + 错误码 + 已成功的部分），无失败时为空串。

        绝不包含模型收尾文本：工具失败时模型仍会编出「根据工具结果…」的答案，
        把它当成执行结果回给人类正是 P1-1 的失真来源。
        """
        failed = self.failed_tool_calls
        if not failed:
            return ""
        lines: list[str] = []
        successful = self.successful_tool_calls
        if successful:
            names = "、".join(dict.fromkeys(str(tool.get("name") or "") for tool in successful))
            lines.append(
                f"已成功执行 {len(successful)} 次：{names}（重试不会重复执行已成功的调用）。"
            )
        lines.append("失败的调用：")
        for tool in failed:
            name = str(tool.get("name") or "未知工具")
            code = str(tool.get("error_code") or DEFAULT_TOOL_FAILURE_ERROR)
            lines.append(f"- {name}：{code}")
        return "\n".join(lines)


    @property
    def failure_code(self) -> str:
        """失败原因的稳定错误码（不含 Provider 内部报文，仅用于状态/日志）。"""
        if not self.succeeded:
            if self.stop_reason:
                return f"RUNNER_{self.stop_reason.upper()}"
            if self.state:
                return f"RUNNER_{self.state.upper()}"
            return "RUNNER_FAILED"
        return "RUNNER_OK"

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "reply": self.reply,
            "succeeded": self.succeeded,
            "user_message": self.user_message,
            "error": self.error,
            "state": self.state,
            "stop_reason": self.stop_reason,
            "approval_required": self.approval_required,
            "pending_tool_calls": [dict(item) for item in self.pending_tool_calls],
            "approval_reason": self.approval_reason,
            "executed": self.executed,
            "executed_tools": self.executed_tools,
            "executed_call_ids": list(self.executed_call_ids),
            "run_status": self.run_status,
            "executed_tool_calls": [dict(item) for item in self.executed_tool_calls],
        }
        if self.conversation is not None:
            payload["conversation"] = _redacted_conversation(self.conversation)
        return payload


@dataclass(slots=True)
class ChannelRunContext:
    """通道 → Runtime runner 的运行上下文（AUD-002/003 + MAJOR-1）。

    通道把「本通道的审批开关」与「人已批准的工具调用」随每条消息传给 Runtime：

    - ``write_approval_required=False`` → 本次执行**整体**免审批（运维显式关闭审批）；
    - ``approved_tool_calls`` 非空 → 审批通过后的重放：Runtime 真实执行**这一批**
      调用并把结果回填给模型（AUD-001 闭环）。``approval_id`` + ``approval_credential``
      是这批调用的审批凭据（MINOR-1），Runtime 执行前校验，防内网调用方自造。

    注意（MAJOR-1）：批准后的重放**不是**对整个任务免审批 —— 审批范围严格等于
    ``approved_tool_calls`` 列出的调用，任务后续出现的其他工具调用会重新挂起续审。
    """

    write_approval_required: bool = True
    approval_id: str = ""
    approved_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 审批凭据（HMAC：审批单号 + 这批调用的指纹）。只有审批状态机在「人已批准」时签发。
    approval_credential: str = ""
    channel: str = ""
    #: 领取本次审批的决策已完成（人已批准）：重放不再重复挂起（否则会自锁成死循环）。
    approved: bool = False
    #: 入站附件（图片/文件…）：``Attachment`` 对象或其 payload dict。通道在调用 runner
    #: 前填入，Runtime 侧转成多模态/工作区路径上下文（t_fd917460）；重放路径同样携带，
    #: 避免「带图写任务」批准后附件丢失。
    attachments: list[Any] = field(default_factory=list)

    @property
    def approval_disabled(self) -> bool:
        """通道配置显式关闭了审批（唯一可以「整体免审批」的产品路径）。"""
        return not bool(self.write_approval_required)

    @property
    def write_authorized(self) -> bool:
        """是否**整体**免写审批。

        旧实现把「本次是人批准后的重放」也算成整体授权，于是批准 ``create_ticket``
        后未列出的 ``delete_ticket``/``privileged`` 工具全被免审执行（MAJOR-1）。
        现在整体授权**只**来自「通道关闭审批」；批准后的重放走 ``approved_tool_calls``
        的有界范围。
        """
        return self.approval_disabled


def normalize_runner_result(value: Any) -> ChannelRunResult:
    """把 runner 回调返回值统一成 :class:`ChannelRunResult`。

    - ``ChannelRunResult`` → 原样；
    - ``Mapping``（``/v1/execute`` 结构）→ :meth:`ChannelRunResult.from_execute_result`；
    - ``str`` / ``None``（旧契约）→ 成功结果（空串仍算成功，保持既有语义）。
    """
    if isinstance(value, ChannelRunResult):
        return value
    if isinstance(value, Mapping):
        return ChannelRunResult.from_execute_result(value)
    return ChannelRunResult(reply=str(value or ""), succeeded=True)


__all__ = [
    "ChannelRunContext",
    "ChannelRunResult",
    "DEFAULT_FAILURE_NOTICE",
    "DEFAULT_TOOL_FAILURE_ERROR",
    "TOOL_CALL_FAILED",
    "normalize_runner_result",
]
