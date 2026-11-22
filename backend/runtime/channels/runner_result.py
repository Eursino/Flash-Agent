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

from dataclasses import dataclass
from typing import Any, Mapping

#: 兜底失败提示：Provider/Runner 都没给出 ``user_message`` 时使用（绝不回空串）。
DEFAULT_FAILURE_NOTICE = "执行失败，本次任务未完成，请稍后重试。"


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
        return cls(
            reply=reply,
            succeeded=bool(result.get("succeeded")),
            user_message=user_message,
            error=str(error) if error else None,
            state=str(state) if state else None,
            stop_reason=str(stop_reason) if stop_reason else None,
        )

    @property
    def notice(self) -> str:
        """对外文案：成功取回复；失败取如实提示（绝不返回空串）。"""
        if self.succeeded:
            return self.reply
        notice = (self.user_message or "").strip()
        return notice or DEFAULT_FAILURE_NOTICE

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
        return {
            "reply": self.reply,
            "succeeded": self.succeeded,
            "user_message": self.user_message,
            "error": self.error,
            "state": self.state,
            "stop_reason": self.stop_reason,
        }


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


__all__ = ["ChannelRunResult", "DEFAULT_FAILURE_NOTICE", "normalize_runner_result"]
