"""Dry Run 执行层（FR-013）：只读工具**真实执行**，写工具以 mock 替代。

需求原文：「支持 Dry Run（只读工具/模拟工具）与 Native 对比执行」。审计缺口
G-16 的判据是「写工具 Mock 替代无效果证据」——所以本模块的价值不在「有个开关」，
而在于**写工具真的不出网、真的没有副作用**，且执行记录如实标记 ``dry_run``，
不会被误读成一次真实执行。

四条不可退让的语义：

1. **fail-closed 判定（BLOCKER-1）**：直通**白名单**是「已被证明只读」的工具
   （``read_tools``）——MCP ``tools/list`` 注解与调用方声明**必须一致地**说只读，
   且至少有一方给出了证据。注解与声明冲突、或任何一方说写、或完全没有只读证据
   的工具，一律按写工具 mock。旧实现取「写工具集合」做黑名单（只认 MCP 注解），
   审计亲跑复现：MCP 把 ``create_ticket`` 标成只读、调用方声明 ``read_only=false``
   → Dry Run **真的写了业务系统**还报 ``side_effects=suppressed``。
2. **写工具不出网**：被 mock 的调用不会路由到 MCP/本地执行器，直接返回确定性
   mock（``dry_run=true`` + ``side_effects=suppressed``）；
3. **只读工具照常真实执行**：Dry Run 的意义是「读到的仍是真数据」；把只读工具也
   mock 掉会让对比结论失去意义（G-16 的另一半）；
4. **无副作用可记/可审批**：写调用由 mock 层拦截，**到不了效果账本**；被 mock 的
   调用不触发风险级审批（没有真实写入可审批）。账本的写集合本身与
   ``classify_tool_semantics().blocked``（写 ∪ 无证据）同一口径（N1），Dry Run 下
   因为 mock 在更外层，账本自然不会有条目。

统计口径：``mocked_write_calls`` 只数被 mock 的调用，``real_read_calls`` **只数
成功执行的只读调用**，失败调用单列 ``failed_calls``（旧实现把真实写/失败调用一并
算成「真实只读调用」，正好掩盖了 BLOCKER-1）；``unverified_tools`` 列出「没有只读
证据（或证据冲突）却进入了执行面」的工具，供审计追责。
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
    failed_calls: int = 0
    mocked_tools: list[str] = field(default_factory=list)
    real_tools: list[str] = field(default_factory=list)
    unverified_tools: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mocked_write_calls": self.mocked_write_calls,
            "real_read_calls": self.real_read_calls,
            "failed_calls": self.failed_calls,
            "mocked_tools": list(self.mocked_tools),
            "real_tools": list(self.real_tools),
            "unverified_tools": list(self.unverified_tools),
            "side_effects": SIDE_EFFECTS_SUPPRESSED,
            "note": (
                "写工具（含注解/声明冲突与无可信只读证据的工具）一律 mock；"
                "真实只读调用只统计成功执行的那部分。"
            ),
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

    ``read_tools`` 是**只读白名单**：只有它里面的工具会真实执行；不在白名单里的
    调用（写工具、注解冲突、没有任何只读证据的未知工具）一律 mock。空白名单意味着
    「一个工具都不真实执行」——这是 fail-closed 的正确方向，而不是「不改变行为」。
    """

    def __init__(
        self,
        inner: ToolExecutor,
        *,
        read_tools: Iterable[str] = (),
        unverified_tools: Iterable[str] = (),
        stats: DryRunStats | None = None,
    ) -> None:
        self.inner = inner
        self.read_tools = frozenset(read_tools)
        #: 没有只读证据（或证据冲突）的工具：被 mock 时单独记录，便于审计追责。
        self.unverified_tools = frozenset(unverified_tools)
        self.stats = stats or DryRunStats()

    async def execute(self, call: ToolCall) -> ToolResult:
        if call.name not in self.read_tools:
            result = mock_write_result(call, started=time.monotonic())
            self.stats.mocked_write_calls += 1
            self.stats.mocked_tools.append(call.name)
            if call.name in self.unverified_tools:
                self.stats.unverified_tools.append(call.name)
            return result
        result = await self.inner.execute(call)
        if result.is_error:
            # 失败调用不是「真实只读命中」：旧实现把它算进 real_read_calls，
            # 于是 BLOCKER-1 里一次真实写被报成「真实只读调用」。
            if result.error_code != "TOOL_NOT_FOUND":
                self.stats.failed_calls += 1
        else:
            self.stats.real_read_calls += 1
            self.stats.real_tools.append(call.name)
        return result


def summarize_tool_results(
    results: Iterable[ToolResult], *, unverified_tools: Iterable[str] = ()
) -> dict[str, Any]:
    """从运行结果的工具结果回算 Dry Run 计数（不依赖执行器实例）。

    ``unverified_tools`` 由调用方按「只读证据判定」传入（执行器/服务同源）。
    """
    verified = frozenset(unverified_tools)
    stats = DryRunStats()
    for result in results:
        if is_dry_run_result(result):
            stats.mocked_write_calls += 1
            stats.mocked_tools.append(result.name)
            if result.name in verified:
                stats.unverified_tools.append(result.name)
        elif result.is_error:
            if result.error_code != "TOOL_NOT_FOUND":
                stats.failed_calls += 1
        else:
            stats.real_read_calls += 1
            stats.real_tools.append(result.name)
            if result.name in verified:
                # 没有只读证据却真实执行了：必须显式暴露（审计追责入口）。
                stats.unverified_tools.append(result.name)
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
