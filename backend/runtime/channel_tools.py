"""通道工具目录（AUD-002）：把生效配置 + MCP 工具目录转成通道 runner 的工具 Schema。

**缺陷背景**：``/v1/execute`` 的工具 Schema **只**来自请求体 ``tools``，而通道
runner（``runtime/service.py::_channel_runner``）从不传 ``tools`` —— 于是生产对话
（企业微信等）永远 0 工具，``tools.allowed`` 与 MCP 集成在产品路径上不可达。

本模块是通道侧的**唯一**工具构造入口，与 ``/v1/execute`` 的过滤口径完全同源：
原生 :func:`build_channel_tool_specs` / :func:`build_channel_tool_catalog` 保留完整
安全元数据，:func:`build_channel_tool_payloads` 仅作为既有通道调用方的字典视图。

1. MCP 端点仍只来自运行环境（``FA_MCP_URL``/``FA_MOCK_MCP_URL``，禁止请求体任意
   URL，避免 SSRF）——即「生效配置里的 MCP 段」在运行期的落地形态；
2. ``tools.allowed`` / ``tools.denied``（None 与 [] 严格区分，M-02）与
   ``runner.max_visible_tools``（UI-12）通过 :class:`runtime.tool_selector.ToolSelector`
   统一生效，未授权工具既不进 Schema 也不允许执行；
3. 每个工具带上 ``risk_level``（``runtime.approvals``），供执行端按风险级决定是否
   挂起审批（AUD-003）。
4. **独立 HTTP 工具（http_request / http_request_write）由本模块自己构造**
   （``runtime.http_tool.build_http_tools``），口径与 ``runtime/service.py`` 的执行集
   完全一致（同一构建函数 + 同一 ``is_enabled`` 开关过滤）。此前只有执行集装配了
   HTTP 工具，通道目录依赖调用方的 ``extra_specs`` 兜底 —— 「配了但看不见」的下发缺口
   由此而来；现在本模块是**唯一**构造入口，任何调用方都拿到同一份目录。

写工具在 ``FA_ALLOW_WRITE_TOOLS`` 未开启时**不进 Schema**（与 ``/v1/execute`` 的
双保险一致）；通道另有风险级审批闸门，开启写工具并不等于免审批。
``http_request_write`` 还要求 ``tools.http_request.allow_write=true``（缺省关闭），
且调用方声明写面可达（``write_tools_enabled``，与 ``/v1/execute`` 的
``write_enabled`` 同一判定）—— 三处口径一致，写工具默认不下发。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from runtime.approvals import normalize_risk_level
from runtime.http_tool import HTTP_TOOL_NAMES, build_http_tools
from runtime.local_tools import registered_tool_specs
from runtime.mcp_client import McpError, McpHttpClient
from runtime.tool_runtime import (
    resolve_authorized_tools,
    resolve_denied_tools,
    resolve_mcp_url,
)
from runtime.tool_selector import ToolSelector
from runtime.types import ToolSpec
from shared.protocols.runner_policy import visible_tools_limit
from shared.protocols.urls import redact_url

logger = logging.getLogger("flashagent.runtime.channel_tools")


def http_tool_specs(
    config: dict[str, Any] | None,
    *,
    write_tools_enabled: bool = False,
) -> list[ToolSpec]:
    """独立 HTTP 工具的 Schema 视图 —— 与执行集**同一构建口径/同一开关过滤**。

    ``runtime/service.py::_local_tools`` 用 ``build_http_tools(config)`` +
    ``tool.is_enabled(config)`` 得到执行集；这里用同一个函数、同一个谓词得到通道目录，
    因此 ``tools.http_request.enabled`` / ``allow_write`` 的开关在两面**同时**生效
    （开启才下发、关闭即消失，不存在「一边有一边没有」）。

    ``write_tools_enabled``：写面是否可达（= ``/v1/execute`` 的 ``write_enabled``：
    ``FA_ALLOW_WRITE_TOOLS`` 或调用方声明写面）。读工具不受它影响；写工具在
    ``tools.http_request.allow_write`` 已开但写面不可达时**不下发**，避免「模型看得见
    却永远执行不到」（执行端会按同一判定把它从 Schema 剔除）。
    """
    specs: list[ToolSpec] = []
    for tool in build_http_tools(config_provider=lambda: config or {}):
        if not tool.is_enabled(config):
            continue
        if not tool.read_only and not write_tools_enabled:
            continue
        specs.append(tool.to_spec())
    return specs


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


@dataclass(slots=True)
class ChannelToolCatalog:
    """Native selected specs plus the production filtering stages that produced them."""

    specs: list[ToolSpec]
    discovered: int = 0
    builtin: int = 0
    pre_policy: int = 0
    excluded: dict[str, str] = field(default_factory=dict)
    discovery_status: str = "not_configured"
    discovery_error: str | None = None


async def build_channel_tool_catalog(
    config: dict[str, Any] | None,
    *,
    timeout_seconds: float = 30.0,
    extra_specs: "list[Any] | None" = None,
    write_tools_enabled: bool = False,
    mcp_url: str | None = None,
) -> ChannelToolCatalog:
    """发现并按生产口径筛选工具，返回保留完整安全元数据的原生 ``ToolSpec``。

    ``mcp_url`` 仅用于调用方已经解析出的可信运行环境端点；省略时仍只读取
    ``FA_MCP_URL`` / ``FA_MOCK_MCP_URL``，请求体不能借此指定任意地址。

    MCP 不可达/无配置时不贡献 MCP specs：通道随后按「无工具场景」处理（关键词兜底审批），
    绝不把「工具发现失败」变成「假装有工具」或「假装执行成功」。

    ``extra_specs``：调用方（``runtime/service.py``）按**自己 app 的生效配置**构造的
    内置工具 Schema（t_a7e0a397 ``local_exec``）——不使用全局注册表，避免同进程内多个
    app/夹具互相覆盖；内置工具与 MCP 工具同样过 ``tools.allowed/denied`` 与
    ``runner.max_visible_tools`` 筛选。

    ``write_tools_enabled``：写面是否可达（与 ``/v1/execute`` 的 ``write_enabled`` 同源）。

    独立 HTTP 工具（``http_request``/``http_request_write``）**在本模块内**用
    :func:`http_tool_specs` 构造 —— 与执行集同一 ``build_http_tools`` + 同一开关过滤，
    不再依赖调用方把它们塞进 ``extra_specs``（W4-R3 的下发缺口：通道目录缺
    ``http_request``，LLM 在企微里只见 ``local_exec``）。

    同名去重口径（审查 MINOR-2 纠正：旧 docstring 写成「调用方优先」，与实现相反）：

    - MCP 发现到的工具最先入列，同名内置条目一律丢弃（``seen`` 先到先得，与执行端
      「MCP 优先」一致）；
    - 独立 HTTP 工具由本模块**权威构造**：调用方 ``extra_specs`` 里的同名条目被丢弃，
      调用方的定义永远覆盖不了模块内置 spec；
    - 其余内置工具按「全局注册表 → 调用方 ``extra_specs``」次序入列，注册表优先，
      调用方只补注册表没有的名字。

    ``write_tools_enabled`` 默认 ``False``（fail-closed，与 ``/v1/execute`` 的
    ``write_enabled=False`` 同向）：省略该参数的新调用方拿不到写工具，不会出现
    「目录下发写工具、执行端剔除」的分叉。
    """
    url = resolve_mcp_url() if mcp_url is None else mcp_url
    specs: list[ToolSpec] = []
    discovered_count = 0
    excluded: dict[str, str] = {}
    discovery_status = "not_configured"
    discovery_error: str | None = None
    if url:
        client = McpHttpClient(url, timeout_seconds=min(max(timeout_seconds, 1.0), 30.0))
        try:
            discovered = await client.list_tools()
            discovery_status = "ok"
        except McpError as exc:
            logger.warning("通道工具发现失败 url=%s error=%s（按无工具场景处理）", redact_url(url), exc)
            discovered = []
            discovery_status = "error"
            discovery_error = str(exc)
        finally:
            await client.aclose()
        discovered_count = len(discovered)
        selection = channel_tool_selector(config).explain(discovered)
        excluded.update(selection.excluded)
        if selection.excluded:
            logger.debug("通道工具被过滤: %s", selection.excluded)
        specs = list(selection.specs)
    # 内置本地工具（扩展点）：与 MCP 工具同源筛选/同源审批（local_exec / 全局注册表）。
    # 无 MCP url 时内置工具仍可用（技能执行不依赖 MCP）。
    #
    # HTTP 工具（``HTTP_TOOL_NAMES``）**只由本模块构造**：调用方 ``extra_specs`` 里的
    # 同名条目被丢弃 —— 否则调用方若能自带一份未过开关的定义，就把这里的
    # ``enabled``/``allow_write``/写面闸门整体绕过去了（下发与执行口径再次分叉）。
    http_names = frozenset(HTTP_TOOL_NAMES)
    caller_specs = [
        spec for spec in (extra_specs or []) if getattr(spec, "name", "") not in http_names
    ]
    builtin_specs = [
        *registered_tool_specs(config),
        *caller_specs,
        # 独立 HTTP 工具：本模块自带构造（与执行集同一 build_http_tools + 同一开关），
        # 任何调用方都不用再兜底，也绕不过闸门。
        *http_tool_specs(config, write_tools_enabled=write_tools_enabled),
    ]
    builtin_selection = channel_tool_selector(config).explain(builtin_specs)
    excluded.update(builtin_selection.excluded)
    seen = {spec.name for spec in specs}
    for spec in builtin_selection.specs:
        if spec.name in seen:
            excluded.setdefault(spec.name, "duplicate")
            continue
        seen.add(spec.name)
        specs.append(spec)
    return ChannelToolCatalog(
        specs=specs,
        discovered=discovered_count,
        builtin=len(builtin_specs),
        pre_policy=discovered_count + len(builtin_specs),
        excluded=excluded,
        discovery_status=discovery_status,
        discovery_error=discovery_error,
    )


async def build_channel_tool_specs(
    config: dict[str, Any] | None,
    *,
    timeout_seconds: float = 30.0,
    extra_specs: "list[Any] | None" = None,
    write_tools_enabled: bool = False,
    mcp_url: str | None = None,
) -> list[ToolSpec]:
    """Native compatibility view of :func:`build_channel_tool_catalog`."""
    catalog = await build_channel_tool_catalog(
        config,
        timeout_seconds=timeout_seconds,
        extra_specs=extra_specs,
        write_tools_enabled=write_tools_enabled,
        mcp_url=mcp_url,
    )
    return catalog.specs


async def build_channel_tool_payloads(
    config: dict[str, Any] | None,
    *,
    timeout_seconds: float = 30.0,
    extra_specs: "list[Any] | None" = None,
    write_tools_enabled: bool = False,
) -> list[dict[str, Any]]:
    """Compatibility view of :func:`build_channel_tool_specs` for channel callers."""
    specs = await build_channel_tool_specs(
        config,
        timeout_seconds=timeout_seconds,
        extra_specs=extra_specs,
        write_tools_enabled=write_tools_enabled,
    )
    return [tool_payload_from_spec(spec) for spec in specs]


__all__ = [
    "ChannelToolCatalog",
    "build_channel_tool_catalog",
    "build_channel_tool_payloads",
    "build_channel_tool_specs",
    "channel_tool_selector",
    "http_tool_specs",
    "tool_payload_from_spec",
]
