"""Session 隔离与 Context Budget（ME-001 / ME-002 / ME-006）。

Session 隔离键：``runtime_id + channel + user_id + conversation_id``；私聊与群聊通过
``conversation_id`` 区分（群聊用 group_id），同一用户在不同群/私聊不会串话。

Context Budget 构成（总窗口 16K / 32K 必须覆盖）：

    total_tokens
      ├─ system_prompt_tokens   系统提示词预算（超出截断）
      ├─ tool_schema_tokens     工具 Schema 预算（超出丢弃低优先工具）
      ├─ output_reserve         输出预留（绝不挤占）
      └─ history_tokens         历史窗口（剩余部分）

估算使用保守字符比（``len/2.5``，中文约 1 字/token，英文约 4 字符/token），
宁可少放历史，也不让请求超窗。压缩阈值默认历史预算的 80%：超过后把较早消息
折叠为一条摘要占位（不调用模型，确定性、可回放）。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

TOKENS_PER_CHAR = 1 / 2.5
SUMMARY_PREFIX = "[历史已压缩]"
RESET_COMMANDS = frozenset({"/new", "／new", "/reset"})


def estimate_tokens(text: str | None) -> int:
    if not text:
        return 0
    return max(1, int(math.ceil(len(text) * TOKENS_PER_CHAR)))


def estimate_message_tokens(message: dict[str, Any]) -> int:
    total = 4  # role/分隔等固定开销
    content = message.get("content")
    if isinstance(content, str):
        total += estimate_tokens(content)
    elif isinstance(content, list):
        total += sum(estimate_tokens(str(item)) for item in content)
    for key in ("tool_calls", "tool_call_id", "name"):
        if message.get(key):
            total += estimate_tokens(str(message[key]))
    return total


@dataclass(frozen=True, slots=True)
class SessionKey:
    runtime_id: str
    channel: str
    user_id: str
    conversation_id: str

    def __post_init__(self) -> None:
        for name, value in (
            ("runtime_id", self.runtime_id), ("channel", self.channel),
            ("user_id", self.user_id), ("conversation_id", self.conversation_id),
        ):
            if not value or any(ch in value for ch in "\x00\n\r/\\"):
                raise ValueError(f"非法 session 片段 {name}={value!r}")

    def as_string(self) -> str:
        return "|".join(
            [self.runtime_id, self.channel, self.user_id, self.conversation_id]
        )

    @classmethod
    def parse(cls, value: str) -> "SessionKey":
        parts = value.split("|")
        if len(parts) != 4:
            raise ValueError("session key 必须包含 4 个片段")
        return cls(*parts)

    def is_group(self) -> bool:
        return self.conversation_id.startswith("group:")


def is_reset_command(text: str) -> bool:
    return (text or "").strip().lower() in RESET_COMMANDS


@dataclass(slots=True)
class ContextBudget:
    total_tokens: int = 32768
    system_prompt_tokens: int = 2048
    tool_schema_tokens: int = 4096
    tool_result_max_tokens: int = 2048
    output_reserve: int = 2048
    #: MAJOR-M3：本次请求图片占用的 token 估算（由 media_context 估算后写入）。
    #: 它是**固定占用**：历史窗口按 ``total - 其它固定项 - media_tokens`` 收缩，
    #: 图片不再游离于预算之外。
    media_tokens: int = 0
    compression_ratio: float = 0.8
    min_history_tokens: int = 1024

    def __post_init__(self) -> None:
        if self.total_tokens < 4096:
            raise ValueError("context window 必须 >= 4096")
        fixed = (
            self.system_prompt_tokens
            + self.tool_schema_tokens
            + self.output_reserve
            + max(0, int(self.media_tokens))
        )
        if fixed >= self.total_tokens:
            raise ValueError("系统提示词/工具 Schema/输出预留/图片之和超出上下文窗口")

    @property
    def history_tokens(self) -> int:
        return max(
            self.min_history_tokens,
            self.total_tokens
            - self.system_prompt_tokens
            - self.tool_schema_tokens
            - self.output_reserve
            - max(0, int(self.media_tokens)),
        )

    @property
    def media_token_capacity(self) -> int:
        """图片最多能占用多少 token（同时受窗口比例与剩余固定空间约束）。

        比例上限用 ``total // 8``（32K 窗口约 4096 tokens）避免图片挤掉对话；
        剩余空间再扣掉最小历史窗口，保证「放得下图片」与「还留得下历史」同时成立。
        """
        remaining = (
            self.total_tokens
            - self.system_prompt_tokens
            - self.tool_schema_tokens
            - self.output_reserve
            - self.min_history_tokens
        )
        return max(0, min(self.total_tokens // 8, remaining))

    @property
    def compression_threshold(self) -> int:
        return int(self.history_tokens * self.compression_ratio)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_tokens": self.total_tokens,
            "system_prompt_tokens": self.system_prompt_tokens,
            "tool_schema_tokens": self.tool_schema_tokens,
            "tool_result_max_tokens": self.tool_result_max_tokens,
            "output_reserve": self.output_reserve,
            "media_tokens": max(0, int(self.media_tokens)),
            "media_token_capacity": self.media_token_capacity,
            "history_tokens": self.history_tokens,
            "compression_threshold": self.compression_threshold,
        }

    @classmethod
    def for_window(cls, total_tokens: int) -> "ContextBudget":
        """按上下文窗口给出默认预算：16K/32K 均可用，比例固定。"""
        total = max(4096, int(total_tokens))
        return cls(
            total_tokens=total,
            system_prompt_tokens=max(1024, total // 16),
            tool_schema_tokens=max(1024, total // 8),
            output_reserve=max(1024, total // 16),
            tool_result_max_tokens=max(512, total // 16),
        )


@dataclass(slots=True)
class FittedContext:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    stats: dict[str, Any] = field(default_factory=dict)


def _truncate_message(message: dict[str, Any], max_tokens: int) -> tuple[dict[str, Any], bool]:
    content = message.get("content")
    if not isinstance(content, str) or estimate_tokens(content) <= max_tokens:
        return message, False
    keep_chars = max(1, int(max_tokens / TOKENS_PER_CHAR))
    truncated = dict(message)
    truncated["content"] = content[:keep_chars] + "…[truncated]"
    return truncated, True


def _tool_schema_name(tool: dict[str, Any]) -> str:
    """OpenAI 工具 Schema 的工具名（``{"type": "function", "function": {...}}``）。"""
    function = tool.get("function") if isinstance(tool, dict) else None
    if isinstance(function, dict):
        return str(function.get("name") or "")
    if isinstance(tool, dict):
        return str(tool.get("name") or "")
    return ""


def fit_context(
    messages: list[dict[str, Any]],
    *,
    budget: ContextBudget,
    system_prompt: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    pinned_tool_names: Iterable[str] | None = None,
) -> FittedContext:
    """把消息与工具裁剪到预算内；绝不丢掉最新一条消息。

    ``pinned_tool_names``（MAJOR-N2）：这些工具的 Schema **不因预算被丢弃**（内置
    privileged 工具如 ``local_exec``）。预算只决定「模型可见 Schema」，审批门控另有
    服务端权威风险注册表兜底；pinned 只是保证技能执行这类核心能力不会静默消失。
    """
    stats: dict[str, Any] = {
        "budget": budget.as_dict(),
        "input_messages": len(messages),
        "input_tools": len(tools or []),
        "dropped_messages": 0,
        "truncated_tool_results": 0,
        "dropped_tools": 0,
        "compressed": False,
    }
    # 1) 系统提示词
    prepared: list[dict[str, Any]] = []
    if system_prompt:
        system_tokens = estimate_tokens(system_prompt)
        if system_tokens > budget.system_prompt_tokens:
            keep = max(1, int(budget.system_prompt_tokens / TOKENS_PER_CHAR))
            system_prompt = system_prompt[:keep] + "…[truncated]"
            stats["system_prompt_truncated"] = True
        prepared.append({"role": "system", "content": system_prompt})

    # 2) 工具 Schema：按顺序保留直到预算耗尽（pinned 工具即使超预算也保留）
    pinned_names = {str(name) for name in (pinned_tool_names or ()) if name}
    kept_tools: list[dict[str, Any]] = []
    dropped_tool_names: list[str] = []
    pinned_kept: list[str] = []
    used_tool_tokens = 0
    for tool in tools or []:
        name = _tool_schema_name(tool)
        cost = estimate_tokens(str(tool))
        over_budget = used_tool_tokens + cost > budget.tool_schema_tokens
        if over_budget and name not in pinned_names:
            stats["dropped_tools"] += 1
            dropped_tool_names.append(name)
            continue
        if over_budget:
            # MAJOR-N2：privileged/核心工具固定保留，如实记录「超预算保留」。
            pinned_kept.append(name)
            stats["tool_schema_budget_exceeded"] = True
        kept_tools.append(tool)
        used_tool_tokens += cost
    stats["tool_schema_tokens_used"] = used_tool_tokens
    stats["dropped_tool_names"] = dropped_tool_names
    stats["pinned_tools_kept"] = pinned_kept

    # 3) 工具结果先截断
    normalized: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "tool":
            message, truncated = _truncate_message(message, budget.tool_result_max_tokens)
            if truncated:
                stats["truncated_tool_results"] += 1
        normalized.append(dict(message))

    # 4) 历史窗口：从最新往回取，超预算的旧消息丢弃
    history_budget = budget.history_tokens - sum(
        estimate_message_tokens(m) for m in prepared
    )
    history_budget = max(budget.min_history_tokens, history_budget)
    kept: list[dict[str, Any]] = []
    used = 0
    for message in reversed(normalized):
        cost = estimate_message_tokens(message)
        if kept and used + cost > history_budget:
            break
        kept.append(message)
        used += cost
    kept.reverse()
    dropped = len(normalized) - len(kept)
    stats["dropped_messages"] = dropped
    stats["history_tokens_used"] = used

    # 5) 压缩阈值：丢弃超过阈值时折叠为一条摘要
    if dropped and used >= budget.compression_threshold:
        kept.insert(0, {
            "role": "system",
            "content": f"{SUMMARY_PREFIX} 共折叠 {dropped} 条较早消息（保持最近对话）。",
        })
        stats["compressed"] = True
    elif dropped:
        stats["compressed"] = False

    final_messages = prepared + kept
    stats["output_messages"] = len(final_messages)
    stats["estimated_tokens"] = sum(estimate_message_tokens(m) for m in final_messages) + (
        used_tool_tokens
    )
    stats["within_budget"] = stats["estimated_tokens"] <= budget.total_tokens
    return FittedContext(messages=final_messages, tools=kept_tools, stats=stats)
