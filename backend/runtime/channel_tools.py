"""通道工具目录（AUD-002）：把生效配置 + MCP 工具目录转成通道 runner 的工具 Schema。

**缺陷背景**：``/v1/execute`` 的工具 Schema **只**来自请求体 ``tools``，而通道
runner（``runtime/service.py::_channel_runner``）从不传 ``tools`` —— 于是生产对话
（企业微信等）永远 0 工具，``tools.allowed`` 与 MCP 集成在产品路径上不可达。

本模块是通道侧的**唯一**工具构造入口，与 ``/v1/execute`` 的过滤口径完全同源：

1. MCP 端点仍只来自运行环境（``FA_MCP_URL``/``FA_MOCK_MCP_URL``，禁止请求体任意
   URL，避免 SSRF）——即「生效配置里的 MCP 段」在运行期的落地形态；
2. ``tools.allowed`` / ``tools.denied``（None 与 [] 严格区分，M-02）与
   ``runner.max_visible_tools``（UI-12）通过 :class:`runtime.tool_selector.ToolSelector`
   统一生效，未授权工具既不进 Schema 也不允许执行；
3. 每个工具带上 ``risk_level``（``runtime.approvals``），供执行端按风险级决定是否
   挂起审批（AUD-003）。

写工具在 ``FA_ALLOW_WRITE_TOOLS`` 未开启时**不进 Schema**（与 ``/v1/execute`` 的
双保险一致）；通道另有风险级审批闸门，开启写工具并不等于免审批。
"""

from __future__ import annotations

import logging
from typing import Any

from runtime.approvals import normalize_risk_level
from runtime.local_tools import registered_tool_specs
from runtime.mcp_client import McpError, McpHttpClient
from runtime.tool_runtime import (
    resolve_authorized_tools,
    resolve_denied_tools,
    resolve_mcp_url,
)
from runtime.tool_selector import ToolSelector
from shared.protocols.runner_policy import visible_tools_limit
from shared.protocols.urls import redact_url

logger = logging.getLogger("flashagent.runtime.channel_tools")


def channel_tool_selector(config: dict[str, Any] | None) -> ToolSelector:
    """通道侧工具筛选器（与 ``/v1/execute`` 同源：allowed/denied/max_visible_tools）。"""
    conf = config or {}
    return ToolSelector(
        authorized=resolve_authorized_tools(conf),
        denied=resolve_denied_tools(conf),
        max_tools=visible_tools_limit(conf.get("runner") or {}),
    )


def tool_payload_from_spec(spec: Any) -> dict[str, Any]:
    """``ToolSpec`` → ``ExecuteRequest.tools`` 的条目（含风险级）。"""
    return {
        "name": spec.name,
        "description": spec.description,
        "parameters": spec.parameters or {"type": "object", "properties": {}},
        "read_only": bool(spec.read_only),
        "risk_level": normalize_risk_level(
            getattr(spec, "risk_level", ""), read_only=bool(spec.read_only)
        ),
    }


async def build_channel_tool_payloads(
    config: dict[str, Any] | None,
    *,
    timeout_seconds: float = 30.0,
    extra_specs: "list[Any] | None" = None,
) -> list[dict[str, Any]]:
    """发现 MCP 工具并按配置筛选后返回可下发 Schema（失败 → 空列表，绝不抛给通道）。

    MCP 不可达/无配置时返回 ``[]``：通道随后按「无工具场景」处理（关键词兜底审批），
    绝不把「工具发现失败」变成「假装有工具」或「假装执行成功」。

    ``extra_specs``：调用方（``runtime/service.py``）按**自己 app 的生效配置**构造的
    内置工具 Schema（t_a7e0a397 ``local_exec``）——不使用全局注册表，避免同进程内多个
    app/夹具互相覆盖；内置工具与 MCP 工具同样过 ``tools.allowed/denied`` 与
    ``runner.max_visible_tools`` 筛选。
    """
    url = resolve_mcp_url()
    payloads: list[dict[str, Any]] = []
    if url:
        client = McpHttpClient(url, timeout_seconds=min(max(timeout_seconds, 1.0), 30.0))
        try:
            discovered = await client.list_tools()
        except McpError as exc:
            logger.warning("通道工具发现失败 url=%s error=%s（按无工具场景处理）", redact_url(url), exc)
            discovered = []
        finally:
            await client.aclose()
        selection = channel_tool_selector(config).explain(discovered)
        if selection.excluded:
            logger.debug("通道工具被过滤: %s", selection.excluded)
        payloads = [tool_payload_from_spec(spec) for spec in selection.specs]
    # 内置本地工具（扩展点）：与 MCP 工具同源筛选/同源审批（local_exec / 全局注册表）。
    # 无 MCP url 时内置工具仍可用（技能执行不依赖 MCP）。
    builtin_specs = [*registered_tool_specs(config), *(extra_specs or [])]
    builtin = channel_tool_selector(config).select(builtin_specs)
    seen = {item["name"] for item in payloads}
    for spec in builtin:
        if spec.name in seen:
            continue
        seen.add(spec.name)
        payloads.append(tool_payload_from_spec(spec))
    return payloads


__all__ = [
    "build_channel_tool_payloads",
    "channel_tool_selector",
    "tool_payload_from_spec",
]
