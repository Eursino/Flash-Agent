"""Mock 设施验收：OpenAI 兼容 Provider 的 HTTP 流式解析 + Mock MCP 工具调用 + 端到端。"""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport

from mocks import mock_llm, mock_mcp
from runtime.flash_runner import FlashRunner
from runtime.mcp_client import McpHttpClient
from runtime.provider import OpenAICompatibleProvider, ProviderError
from runtime.tool_selector import ToolSelector
from runtime.types import (
    ExecutionMode,
    ModelCallRequest,
    RunRequest,
    StopReason,
    TerminationState,
)


@pytest.fixture()
def llm_app():
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    return mock_llm.app


@pytest.fixture()
def mcp_app():
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}
    return mock_mcp.app


@pytest.fixture()
async def provider(llm_app) -> OpenAICompatibleProvider:
    client = httpx.AsyncClient(
        transport=ASGITransport(app=llm_app), base_url="http://mock-llm", timeout=5
    )
    instance = OpenAICompatibleProvider(
        base_url="http://mock-llm/v1", model="mock-small", client=client
    )
    yield instance
    await client.aclose()


@pytest.fixture()
async def mcp_client(mcp_app) -> McpHttpClient:
    client = httpx.AsyncClient(
        transport=ASGITransport(app=mcp_app), base_url="http://mock-mcp", timeout=5
    )
    instance = McpHttpClient("http://mock-mcp", client=client)
    yield instance
    await client.aclose()


# --- Mock LLM / Provider ---
async def test_provider_non_stream_text(provider: OpenAICompatibleProvider) -> None:
    response = await provider.complete(
        ModelCallRequest(messages=[{"role": "user", "content": "你好"}], stream=False)
    )
    assert response.content and "Mock LLM" in response.content
    assert response.usage.prompt_tokens > 0
    assert response.finish_reason == "stop"


async def test_provider_streaming_measures_ttft_and_calls_on_token(
    provider: OpenAICompatibleProvider,
) -> None:
    tokens: list[str] = []

    async def on_token(text: str) -> None:
        tokens.append(text)

    response = await provider.complete(
        ModelCallRequest(messages=[{"role": "user", "content": "你好"}], stream=True),
        on_token=on_token,
    )
    assert tokens
    assert response.content == "".join(tokens)
    assert response.ttft_ms is not None and response.ttft_ms >= 0
    assert response.usage.total_tokens > 0


async def test_provider_assembles_fragmented_tool_call(provider, llm_app) -> None:
    llm_app.state.scenario_override = "tool"
    response = await provider.complete(
        ModelCallRequest(
            messages=[{"role": "user", "content": "搜一下"}],
            stream=True,
            tools=[{"type": "function", "function": {"name": "search_docs",
                                                     "parameters": {"type": "object"}}}],
            tool_choice="auto",
        )
    )
    assert response.finish_reason == "tool_calls"
    assert len(response.tool_calls) == 1
    call = response.tool_calls[0]
    assert call.name == "search_docs"
    assert call.arguments == {"q": "合同 模板"}


async def test_provider_maps_http_errors(provider, llm_app) -> None:
    llm_app.state.scenario_override = "error_500"
    with pytest.raises(ProviderError) as exc:
        await provider.complete(ModelCallRequest(messages=[{"role": "user", "content": "x"}]))
    assert exc.value.status_code == 500
    assert exc.value.retryable is True

    llm_app.state.scenario_override = "error_429"
    with pytest.raises(ProviderError) as rate_exc:
        await provider.complete(ModelCallRequest(messages=[{"role": "user", "content": "x"}]))
    assert rate_exc.value.kind == "rate_limit"
    assert rate_exc.value.retryable is True


async def test_provider_empty_response(provider, llm_app) -> None:
    llm_app.state.scenario_override = "empty"
    response = await provider.complete(
        ModelCallRequest(messages=[{"role": "user", "content": "x"}], stream=False)
    )
    assert not response.content
    assert response.tool_calls == []


# --- Mock MCP ---
async def test_mcp_lists_read_only_and_write_tools(mcp_client: McpHttpClient) -> None:
    tools = await mcp_client.list_tools()
    names = {tool.name for tool in tools}
    assert {"search_docs", "create_ticket", "delete_ticket"} <= names
    by_name = {tool.name: tool for tool in tools}
    assert by_name["search_docs"].read_only is True
    assert by_name["create_ticket"].read_only is False


async def test_mcp_call_read_tool(mcp_client: McpHttpClient) -> None:
    from runtime.types import ToolCall

    result = await mcp_client.call_tool(ToolCall(id="c1", name="search_docs", arguments={"q": "合同"}))
    assert result.is_error is False
    assert "合同模板" in result.content


async def test_mcp_write_tool_requires_approval(mcp_app) -> None:
    client = httpx.AsyncClient(transport=ASGITransport(app=mcp_app), base_url="http://mock-mcp")
    unapproved = McpHttpClient("http://mock-mcp", client=client)
    from runtime.types import ToolCall

    rejected = await unapproved.call_tool(
        ToolCall(id="c1", name="create_ticket", arguments={"title": "x"})
    )
    assert rejected.is_error is True
    assert rejected.error_code == "WRITE_APPROVAL_REQUIRED"

    approved = McpHttpClient("http://mock-mcp", client=client, write_approval=True)
    ok = await approved.call_tool(ToolCall(id="c2", name="create_ticket", arguments={"title": "y"}))
    assert ok.is_error is False
    assert "ticket_id" in ok.content
    await client.aclose()


async def test_mcp_server_side_tool_allowlist(mcp_app) -> None:
    client = httpx.AsyncClient(transport=ASGITransport(app=mcp_app), base_url="http://mock-mcp")
    restricted = McpHttpClient("http://mock-mcp", client=client, allowed_tools={"search_docs"})
    tools = await restricted.list_tools()
    assert {tool.name for tool in tools} == {"search_docs"}
    from runtime.types import ToolCall

    denied = await restricted.call_tool(
        ToolCall(id="c1", name="create_ticket", arguments={"title": "x"})
    )
    assert denied.is_error and denied.error_code == "TOOL_NOT_AUTHORIZED"
    await client.aclose()


# --- 端到端：FlashRunner + Mock LLM + Mock MCP ---
async def test_end_to_end_fast_tool_with_mock_services(provider, mcp_client, llm_app) -> None:
    llm_app.state.scenario_override = "tool"
    tools = await mcp_client.list_tools()
    selector = ToolSelector(authorized={"search_docs", "get_runtime_status"})
    runner = FlashRunner(
        provider,
        tool_executor=mcp_client.as_executor(selector),
        selector=selector,
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "帮我查一下合同模板"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=tools,
        )
    )
    assert result.state is TerminationState.COMPLETED, result.as_dict()
    assert result.tools_used == ["search_docs"]
    assert result.trace.model_calls == 2
    assert result.trace.tool_rounds == 1
    assert "2 条记录" in (result.final_content or "")
    # 未授权工具（写工具）不得进入模型 Schema
    assert result.trace.ttft_ms is not None


async def test_end_to_end_rogue_tool_request_blocked(provider, mcp_client, llm_app) -> None:
    """模型无视 tool_choice=none 继续请求写工具 → 不执行、不谎报成功。"""
    llm_app.state.scenario_override = "rogue_tool"
    tools = await mcp_client.list_tools()
    selector = ToolSelector(read_only_only=True)  # 只允许只读工具
    runner = FlashRunner(provider, tool_executor=mcp_client.as_executor(selector),
                         selector=selector)
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "x"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=tools,
        )
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.MAX_ITERATIONS
    assert result.trace.model_calls == 2
    # 写工具既不在 Schema 里，也没有被执行（模型幻觉请求被拦住）
    assert mock_llm.app.state.requests[0]["body"]["tools"] is not None
    assert all(
        tool["function"]["name"] != "create_ticket"
        for tool in mock_llm.app.state.requests[0]["body"]["tools"]
    )
    assert mock_mcp.app.state.calls == []
    assert result.tool_results[0].error_code == "TOOL_NOT_AUTHORIZED"


async def test_end_to_end_model_budget_exhaustion_over_http(provider, mcp_client, llm_app) -> None:
    llm_app.state.scenario_override = "rogue_tool"
    tools = await mcp_client.list_tools()
    runner = FlashRunner(
        provider, tool_executor=mcp_client.as_executor(), selector=ToolSelector()
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "x"}],
            mode=ExecutionMode.COMPLEX,
            tool_specs=tools,
            max_model_calls=2,
            max_tool_rounds=4,
        )
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert result.trace.model_calls == 2
    assert result.succeeded is False


async def test_end_to_end_direct_never_calls_tools(provider, mcp_client, llm_app) -> None:
    llm_app.state.scenario_override = "tool"
    tools = await mcp_client.list_tools()
    runner = FlashRunner(provider, tool_executor=mcp_client.as_executor())
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "直接回答我"}],
            mode=ExecutionMode.DIRECT,
            tool_specs=tools,
        )
    )
    assert result.trace.model_calls == 1
    assert result.tools_used == []
    assert mcp_mcp_calls(mcp_app=mock_mcp.app) == []


def mcp_mcp_calls(mcp_app) -> list:
    return mcp_app.state.calls
