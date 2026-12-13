"""OpenAI 兼容 Provider 客户端（开发期对接 Mock LLM）。

- 每次 `complete()` 只发一次 HTTP 请求；**不在内部隐式重试**（FR-002 要求计数可控，
  恢复/重试由 Runner 显式发起并计入恢复预算）。
- 流式解析支持 content / reasoning_content / tool_calls 增量。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx

from runtime.types import ModelCallRequest, ModelCallResponse, ToolCall, Usage

logger = logging.getLogger(__name__)

TokenCallback = Callable[[str], Awaitable[None] | None]


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, kind: str = "provider_error",
                 status_code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        if self.kind in {"timeout", "connection", "rate_limit"}:
            return True
        return self.status_code is not None and (
            self.status_code in {408, 409, 429} or self.status_code >= 500
        )


class ChatProvider(Protocol):
    supports_streaming: bool

    async def complete(
        self,
        request: ModelCallRequest,
        *,
        on_token: TokenCallback | None = None,
        on_reasoning: TokenCallback | None = None,
    ) -> ModelCallResponse: ...

    async def aclose(self) -> None: ...


async def _maybe_await(value: Any) -> None:
    if asyncio.iscoroutine(value):
        await value


class OpenAICompatibleProvider:
    """最小可用的 OpenAI /chat/completions 客户端。"""

    supports_streaming = True

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout_seconds: float = 30.0,
        client: httpx.AsyncClient | None = None,
        vendor: str | None = None,
        enable_thinking: bool | None = None,
        reasoning_effort: str | None = None,
        extra_params: dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key or ""
        self.timeout_seconds = timeout_seconds
        self._client = client
        self._owns_client = client is None
        from runtime.compat.vendor_adapter import VendorAdapter

        self.adapter = VendorAdapter(
            vendor=vendor or "generic",
            enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort,
            extra_params=extra_params,
        )
        self.last_adaptation: dict[str, Any] = {}
        self.last_diagnostics: dict[str, Any] = {}

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _record_diagnostics(
        self, request: ModelCallRequest, response: ModelCallResponse
    ) -> None:
        """记录一行**不含密钥**的响应诊断（诊断 §9.4）。

        最大排障障碍是「日志无法回答这次请求到底带没带 tools」；这里固定记录
        ``tools_count`` / ``tool_choice`` / ``finish_reason`` / ``content_bytes`` /
        ``vendor`` / ``adapter.applied-unsupported``。**绝不记录消息与密钥内容**。
        """
        adaptation = self.last_adaptation or {}
        diagnostics = {
            "vendor": str(self.adapter.vendor),
            "model": request.model or self.model,
            "tools_count": len(request.tools or []),
            "tool_choice": request.tool_choice,
            "finish_reason": response.finish_reason,
            "content_bytes": len((response.content or "").encode("utf-8")),
            "reasoning_bytes": len((response.reasoning_content or "").encode("utf-8")),
            "tool_calls": len(response.tool_calls),
            "adapter.applied": list(adaptation.get("applied") or []),
            "adapter.unsupported": [
                str(item.get("parameter"))
                for item in (adaptation.get("unsupported") or [])
                if isinstance(item, dict)
            ],
            # R2 / MINOR-4：同一字段互斥配置的显式冲突（如 DeepSeek
            # enable_thinking=false 与 reasoning_effort=high），不再静默覆盖。
            "adapter.conflicts": [
                str(item.get("parameter"))
                for item in (adaptation.get("conflicts") or [])
                if isinstance(item, dict)
            ],
        }
        self.last_diagnostics = diagnostics
        logger.info("provider response diagnostics %s", diagnostics)

    def _payload(self, request: ModelCallRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model or self.model,
            "messages": request.messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "stream": request.stream,
        }
        if request.tools:
            payload["tools"] = request.tools
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
        if request.stream:
            payload["stream_options"] = {"include_usage": True}
        payload, adaptation = self.adapter.apply(payload)
        self.last_adaptation = adaptation
        return payload

    async def complete(
        self,
        request: ModelCallRequest,
        *,
        on_token: TokenCallback | None = None,
        on_reasoning: TokenCallback | None = None,
    ) -> ModelCallResponse:
        url = f"{self.base_url}/chat/completions"
        started = time.monotonic()
        try:
            if request.stream:
                response = await self._stream(url, request, started, on_token, on_reasoning)
                self._record_diagnostics(request, response)
                return response
            response = await self._http().post(
                url, json=self._payload(request), headers=self._headers()
            )
            self._raise_for_status(response)
            data = response.json()
            parsed = self._parse_completion(data, started)
            self._record_diagnostics(request, parsed)
            return parsed
        except httpx.TimeoutException as exc:
            raise ProviderError(f"Provider 超时: {exc}", kind="timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"Provider 连接失败: {exc}", kind="connection") from exc

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        kind = "rate_limit" if response.status_code == 429 else "http_status"
        detail = response.text[:200] if response.text else ""
        raise ProviderError(
            f"Provider HTTP {response.status_code}: {detail}",
            kind=kind,
            status_code=response.status_code,
        )

    async def _stream(
        self,
        url: str,
        request: ModelCallRequest,
        started: float,
        on_token: TokenCallback | None,
        on_reasoning: TokenCallback | None,
    ) -> ModelCallResponse:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        protocol_done = False
        usage = Usage()
        ttft_ms: int | None = None

        async with self._http().stream(
            "POST", url, json=self._payload(request), headers=self._headers()
        ) as response:
            if response.status_code >= 400:
                await response.aread()
                self._raise_for_status(response)
            async for line in response.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    protocol_done = True
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError as exc:
                    raise ProviderError(
                        f"流式响应不是合法 JSON: {payload[:80]}", kind="invalid_response"
                    ) from exc
                if usage_block := chunk.get("usage"):
                    usage = _parse_usage(usage_block)
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    reasoning_parts.append(reasoning)
                    if ttft_ms is None:
                        ttft_ms = int((time.monotonic() - started) * 1000)
                    if on_reasoning is not None:
                        await _maybe_await(on_reasoning(reasoning))
                text = delta.get("content")
                if text:
                    content_parts.append(text)
                    if ttft_ms is None:
                        ttft_ms = int((time.monotonic() - started) * 1000)
                    if on_token is not None:
                        await _maybe_await(on_token(text))
                for call_delta in delta.get("tool_calls") or []:
                    index = int(call_delta.get("index", 0))
                    slot = tool_calls.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    if call_delta.get("id"):
                        slot["id"] = call_delta["id"]
                    function = call_delta.get("function") or {}
                    if function.get("name"):
                        slot["name"] += function["name"]
                    if function.get("arguments"):
                        slot["arguments"] += function["arguments"]

        parsed_calls: list[ToolCall] = []
        for index in sorted(tool_calls):
            slot = tool_calls[index]
            if not slot["name"]:
                continue
            parsed_calls.append(
                ToolCall(
                    id=slot["id"] or f"call_{index}",
                    name=slot["name"],
                    arguments=_parse_arguments(slot["arguments"]),
                    raw_arguments=slot["arguments"] or None,
                )
            )
        return ModelCallResponse(
            content="".join(content_parts) or None,
            reasoning_content="".join(reasoning_parts) or None,
            tool_calls=parsed_calls,
            finish_reason=finish_reason,
            stream_incomplete=finish_reason is None and not protocol_done,
            usage=usage,
            ttft_ms=ttft_ms,
            model=request.model or self.model,
        )

    def _parse_completion(self, data: dict[str, Any], started: float) -> ModelCallResponse:
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError("Provider 响应缺少 choices", kind="invalid_response")
        message = choices[0].get("message") or {}
        calls = [
            ToolCall(
                id=call.get("id") or f"call_{index}",
                name=(call.get("function") or {}).get("name", ""),
                arguments=_parse_arguments((call.get("function") or {}).get("arguments", "")),
                raw_arguments=(call.get("function") or {}).get("arguments"),
            )
            for index, call in enumerate(message.get("tool_calls") or [])
        ]
        return ModelCallResponse(
            content=message.get("content"),
            reasoning_content=message.get("reasoning_content"),
            tool_calls=[call for call in calls if call.name],
            finish_reason=choices[0].get("finish_reason"),
            usage=_parse_usage(data.get("usage") or {}),
            ttft_ms=int((time.monotonic() - started) * 1000),
            model=data.get("model", self.model),
        )


def _parse_usage(block: dict[str, Any]) -> Usage:
    prompt = int(block.get("prompt_tokens") or 0)
    completion = int(block.get("completion_tokens") or 0)
    total = int(block.get("total_tokens") or (prompt + completion))
    return Usage(
        prompt_tokens=prompt, completion_tokens=completion, total_tokens=total,
        estimated=not bool(block),
    )


def _parse_arguments(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {"__unparsed__": raw[:500]}
    return value if isinstance(value, dict) else {"value": value}


class ScriptedProvider:
    """测试用 Provider：按脚本返回响应，并记录每次请求。

    `script` 元素可以是 ModelCallResponse 或 Exception（抛出）。
    超出脚本长度时重复最后一个响应。
    """

    supports_streaming = True

    def __init__(self, script: list[ModelCallResponse | Exception], *, token_chunk: int = 4):
        self.script = list(script)
        self.requests: list[ModelCallRequest] = []
        self.token_chunk = token_chunk
        self.closed = False

    async def complete(
        self,
        request: ModelCallRequest,
        *,
        on_token: TokenCallback | None = None,
        on_reasoning: TokenCallback | None = None,
    ) -> ModelCallResponse:
        self.requests.append(request)
        index = min(len(self.requests) - 1, len(self.script) - 1)
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        if request.stream and on_token is not None and item.content:
            text = item.content
            for start in range(0, len(text), self.token_chunk):
                await _maybe_await(on_token(text[start:start + self.token_chunk]))
        return item

    async def aclose(self) -> None:
        self.closed = True
