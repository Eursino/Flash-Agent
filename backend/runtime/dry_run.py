"""Dry Run 执行层（FR-013）：只读工具**真实执行**，写工具以 mock 替代。

需求原文：「支持 Dry Run（只读工具/模拟工具）与 Native 对比执行」。审计缺口
G-16 的判据是「写工具 Mock 替代无效果证据」——所以本模块的价值不在「有个开关」，
而在于**写工具真的不出网、真的没有副作用**，且执行记录如实标记 ``dry_run``，
不会被误读成一次真实执行。

三条不可退让的语义：

1. **写工具不出网**：命中写工具名集合的调用不会路由到 MCP/本地执行器，直接返回
   确定性 mock（``dry_run=true`` + ``side_effects=suppressed``）；
2. **只读工具照常真实执行**：Dry Run 的意义是「读到的仍是真数据」；把只读工具也
   mock 掉会让对比结论失去意义（G-16 的另一半）；
3. **无副作用可记/可审批**：写调用不进效果账本（``NonIdempotentWriteGuard`` 只收
   ``write_tools``，Dry Run 传入空集合），也不触发风险级审批（没有真实写入可审批）。

写工具集合从「MCP ``tools/list`` 发现结果 + 请求声明」推导，与生产写审批闸门同源，
不另立一份名单（避免 Dry Run 与真实执行对「哪些是写工具」的判断不一致）。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from runtime.flash_runner import ToolExecutor
from runtime.types import ToolCall, ToolResult

DRY_RUN_FLAG = "dry_run"
SIDE_EFFECTS_SUPPRESSED = "suppressed"
DRY_RUN_MARKER = "此调用为 Dry Run 模拟，未产生业务副作用。"


@dataclass(slots=True)
class DryRunStats:
    """一次 Dry Run 执行里「哪些真的跑了 / 哪些只是模拟」的实际计数。"""

    mocked_write_calls: int = 0
    real_read_calls: int = 0
    mocked_tools: list[str] = field(default_factory=list)
    real_tools: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mocked_write_calls": self.mocked_write_calls,
            "real_read_calls": self.real_read_calls,
            "mocked_tools": list(self.mocked_tools),
            "real_tools": list(self.real_tools),
            "side_effects": SIDE_EFFECTS_SUPPRESSED,
        }


def mock_write_result(call: ToolCall, *, started: float | None = None) -> ToolResult:
    """写工具的 Dry Run 结果：结构上像一次成功调用，内容上明确「什么都没写」。"""
    payload = {
        DRY_RUN_FLAG: True,
        "mocked": True,
        "side_effects": SIDE_EFFECTS_SUPPRESSED,
        "tool": call.name,
        "arguments": call.arguments,
        "note": DRY_RUN_MARKER,
    }
    elapsed_ms = 0
    if started is not None:
        elapsed_ms = int((time.monotonic() - started) * 1000)
    return ToolResult(
        call_id=call.id,
        name=call.name,
        content=json.dumps(payload, ensure_ascii=False),
        elapsed_ms=elapsed_ms,
    )


def is_dry_run_result(result: ToolResult) -> bool:
    """判断一条工具结果是否来自 Dry Run 的写工具 mock（按内容标记，不看调用名）。"""
    if result.is_error:
        return False
    text = (result.content or "").strip()
    if not text.startswith("{"):
        return False
    try:
        payload = json.loads(text)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get(DRY_RUN_FLAG) is True


class DryRunToolExecutor:
    """写工具 mock、只读工具直通的执行器包装（FR-013）。

    ``write_tools`` 为空时不改变行为（没有写工具被调用就没有可 mock 的对象）；
    这不是 fail-open —— 哪些调用是写工具由调用方按 MCP 发现结果显式给出，
    未声明为写工具的工具本来就是只读路径。
    """

    def __init__(
        self,
        inner: ToolExecutor,
        *,
        write_tools: Iterable[str],
        stats: DryRunStats | None = None,
    ) -> None:
        self.inner = inner
        self.write_tools = frozenset(write_tools)
        self.stats = stats or DryRunStats()

    async def execute(self, call: ToolCall) -> ToolResult:
        if call.name in self.write_tools:
            result = mock_write_result(call, started=time.monotonic())
            self.stats.mocked_write_calls += 1
            self.stats.mocked_tools.append(call.name)
            return result
        result = await self.inner.execute(call)
        if result.error_code != "TOOL_NOT_FOUND":
            self.stats.real_read_calls += 1
            self.stats.real_tools.append(call.name)
        return result


def summarize_tool_results(results: Iterable[ToolResult]) -> dict[str, Any]:
    """从运行结果的工具结果回放缓算 Dry Run 计数（不依赖执行器实例）。"""
    stats = DryRunStats()
    for result in results:
        if is_dry_run_result(result):
            stats.mocked_write_calls += 1
            stats.mocked_tools.append(result.name)
        elif result.error_code != "TOOL_NOT_FOUND":
            stats.real_read_calls += 1
            stats.real_tools.append(result.name)
    return stats.as_dict()


__all__ = [
    "DRY_RUN_FLAG",
    "DRY_RUN_MARKER",
    "SIDE_EFFECTS_SUPPRESSED",
    "DryRunStats",
    "DryRunToolExecutor",
    "is_dry_run_result",
    "mock_write_result",
    "summarize_tool_results",
]
