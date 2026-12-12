"""内置本地工具注册表（扩展点）：为 ``local_exec`` 等**非 MCP** 内置工具留好接口。

lead 预告的下一批（``t_a7e0a397``）会新增 ``local_exec``（``risk_level=privileged``）
与技能脚本落盘。本模块让内置工具**复用同一套风险级审批闸门**，不需要改 Runner：

1. 内置工具的 ``ToolSpec.risk_level`` 与 MCP 工具完全同源（``runtime.approvals``）：
   只要声明为 ``business_write``/``privileged``，``ToolApprovalPolicy`` 就会在**执行前**
   挂起并要求人工审批；未声明风险级的写类内置工具按 ``business_write`` fail-closed。
2. 内置工具的副作用不经过 MCP，因此 MCP 侧的 ``X-MCP-Write-Approval`` 第二层防线
   对它不存在 —— 唯一闸门就是 Runtime 侧的风险级闸门。所以注册写类内置工具时
   ``read_only`` 必须为 ``False``（否则闸门会被跳过），并且注册表不会把写工具
   伪装成只读工具。
3. 执行路由由 :class:`LocalToolExecutor` 承担，``build_tool_executor`` 通过
   ``CompositeToolExecutor`` 把它与 MCP 执行器组合（MCP 优先，未命中再问本地），
   因此新增内置工具**不需要**改 ``/v1/execute`` 或 Runner。

本模块默认空注册表（当前产品路径不注册任何内置工具），行为与既有一致。
"""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from runtime.approvals import normalize_risk_level
from runtime.types import ToolCall, ToolResult, ToolSpec

#: 内置工具处理器：接收工具参数，返回字符串或任意可 JSON 序列化的对象（可以是协程）。
#: 也允许 ``(arguments, call)`` 两参形态（需要 call_id 的工具，如 local_exec）。
LocalToolHandler = Callable[..., Any]

#: 配置开关谓词：``enabled_for(config) -> bool``；缺省表示「总是可用」。
LocalToolPredicate = Callable[[dict[str, Any] | None], bool]


@dataclass(slots=True)
class LocalTool:
    """一个内置工具：Schema 元数据 + 真实执行处理器。"""

    name: str
    handler: LocalToolHandler
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    read_only: bool = False
    risk_level: str = ""
    #: 配置开关（t_a7e0a397）：返回 False 表示该配置下工具不下发、执行端也拒绝。
    enabled_for: LocalToolPredicate | None = None

    @property
    def effective_risk_level(self) -> str:
        return normalize_risk_level(self.risk_level, read_only=self.read_only)

    def is_enabled(self, config: dict[str, Any] | None) -> bool:
        if self.enabled_for is None:
            return True
        try:
            return bool(self.enabled_for(config))
        except Exception:  # noqa: BLE001 - 开关谓词异常按「不可用」fail-closed
            return False

    def handler_takes_call(self) -> bool:
        try:
            parameters = inspect.signature(self.handler).parameters.values()
        except (TypeError, ValueError):  # pragma: no cover - 内建函数等无法签名
            return False
        positional = [
            item for item in parameters
            if item.kind in (item.POSITIONAL_ONLY, item.POSITIONAL_OR_KEYWORD)
        ]
        return len(positional) >= 2

    def to_spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            parameters=self.parameters or {"type": "object", "properties": {}},
            read_only=bool(self.read_only),
            server="builtin",
            risk_level=self.effective_risk_level,
            # 本仓自己的注册表就是**明确的表态方**（与 MCP 注解不同，它总在场）。
            read_only_evidence=bool(self.read_only),
        )


_REGISTRY: dict[str, LocalTool] = {}


def register_local_tool(
    name: str,
    handler: LocalToolHandler,
    *,
    description: str = "",
    parameters: dict[str, Any] | None = None,
    read_only: bool = False,
    risk_level: str = "",
    enabled_for: LocalToolPredicate | None = None,
) -> LocalTool:
    """注册一个内置工具（覆盖同名注册）。

    ``risk_level`` 缺省时按 ``read_only`` fail-closed 推导：只读 → ``read_only``，
    写类 → ``business_write``。``local_exec`` 这类高危工具应显式传 ``privileged``。
    ``enabled_for`` 是配置开关谓词（t_a7e0a397）：返回 False 时该配置下工具既不下发
    也不允许执行（例如管理员设置 ``tools.local_exec=false``）。
    """
    if not name:
        raise ValueError("内置工具必须有名称")
    tool = LocalTool(
        name=name,
        handler=handler,
        description=description,
        parameters=dict(parameters or {}),
        read_only=bool(read_only),
        risk_level=risk_level,
        enabled_for=enabled_for,
    )
    _REGISTRY[name] = tool
    return tool


def registered_tools(config: dict[str, Any] | None = None) -> list[LocalTool]:
    """注册表中的内置工具；传 ``config`` 时按各工具的配置开关过滤。"""
    if config is None:
        return [tool for tool in _REGISTRY.values()]
    return [tool for tool in _REGISTRY.values() if tool.is_enabled(config)]


#: 配置未提供的哨兵：``registered_tool_specs()`` 不传参 = 不过滤（历史行为）。
_UNSET: Any = object()


def registered_tool_specs(config: Any = _UNSET) -> list[ToolSpec]:
    """注册表中的工具 Schema（供 ``/v1/execute`` 与通道工具目录合并）。

    ``config`` 传入生效配置时按工具开关过滤（t_a7e0a397：``tools.local_exec``）；
    不传参（历史调用/测试）时返回全部已注册工具。
    """
    tools = registered_tools() if config is _UNSET else registered_tools(config)
    return [tool.to_spec() for tool in tools]


def registered_write_tools(config: Any = _UNSET) -> set[str]:
    """写类内置工具名（用于非幂等效果账本与「未授权写工具不下发」）。"""
    tools = registered_tools() if config is _UNSET else registered_tools(config)
    return {
        tool.name for tool in tools if tool.effective_risk_level != "read_only"
    }


def clear_local_tools() -> None:
    """清空注册表（测试夹具用）。"""
    _REGISTRY.clear()


class LocalToolExecutor:
    """把内置工具包装成 Runner 的 ``ToolExecutor``（按名称路由，未知 → TOOL_NOT_FOUND）。"""

    def __init__(self, tools: Iterable[LocalTool] | None = None) -> None:
        self.tools = {tool.name: tool for tool in (tools if tools is not None else _REGISTRY.values())}

    async def execute(self, call: ToolCall) -> ToolResult:
        started = time.monotonic()
        tool = self.tools.get(call.name)
        if tool is None:
            return ToolResult(
                call_id=call.id, name=call.name, content=f"未知工具: {call.name}",
                is_error=True, error_code="TOOL_NOT_FOUND",
            )
        try:
            arguments = dict(call.arguments or {})
            value = (
                tool.handler(arguments, call)
                if tool.handler_takes_call()
                else tool.handler(arguments)
            )
            if hasattr(value, "__await__"):
                value = await value  # type: ignore[misc]
            if isinstance(value, ToolResult):
                # 处理器可以直接返回结构化结果（需要自定义 error_code 的内置工具）
                result = value
                if not result.call_id:
                    result = ToolResult(
                        call_id=call.id, name=call.name, content=result.content,
                        is_error=result.is_error, error_code=result.error_code,
                        elapsed_ms=result.elapsed_ms,
                    )
                return result
            content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            return ToolResult(
                call_id=call.id, name=call.name, content=content,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:  # 工具异常转结构化错误回填给模型，不冒泡
            return ToolResult(
                call_id=call.id, name=call.name,
                content=f"工具执行失败: {type(exc).__name__}: {exc}",
                is_error=True, error_code="TOOL_EXECUTION_FAILED",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )


def registered_executor() -> LocalToolExecutor | None:
    return LocalToolExecutor() if _REGISTRY else None


__all__ = [
    "LocalTool",
    "LocalToolExecutor",
    "LocalToolHandler",
    "clear_local_tools",
    "register_local_tool",
    "registered_executor",
    "registered_tool_specs",
    "registered_tools",
    "registered_write_tools",
]
