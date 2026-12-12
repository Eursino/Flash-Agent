"""A-08 / PV-001~006：供应商适配、参数白名单、thinking 关闭与能力矩阵。"""

from __future__ import annotations

import json

import httpx
import pytest

from runtime.compat.vendor_adapter import VendorAdapter
from runtime.provider import OpenAICompatibleProvider
from runtime.types import ModelCallRequest
from shared.protocols.providers import (
    ProviderSpecError,
    STATUS_UNSUPPORTED,
    STATUS_VERIFIED,
    build_request_patch,
    capabilities_matrix,
    detect_vendor,
    validate_extra_params,
)


def _response() -> dict:
    return {
        "id": "chatcmpl-test",
        "model": "mock",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }


async def _call_and_capture(**provider_kwargs) -> dict:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode())
        return httpx.Response(200, json=_response())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(
        base_url="http://vendor.local/v1", model="mock-model", client=client, **provider_kwargs
    )
    try:
        await provider.complete(
            ModelCallRequest(messages=[{"role": "user", "content": "ping"}], stream=False)
        )
    finally:
        await client.aclose()
    captured["adaptation"] = provider.last_adaptation
    return captured


@pytest.mark.asyncio
async def test_strata_disables_thinking_natively():
    captured = await _call_and_capture(
        vendor="strata", enable_thinking=False, reasoning_effort="none"
    )
    assert captured["payload"]["enable_thinking"] is False
    assert captured["payload"]["reasoning_effort"] == "none"
    assert captured["adaptation"]["supported"] is True


@pytest.mark.asyncio
async def test_llama_cpp_uses_chat_template_kwargs():
    captured = await _call_and_capture(
        vendor="llama_cpp", enable_thinking=False, extra_params={"top_k": 20}
    )
    assert captured["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["payload"]["top_k"] == 20
    assert "enable_thinking" not in captured["payload"]


@pytest.mark.asyncio
async def test_vllm_extra_params_and_thinking():
    captured = await _call_and_capture(
        vendor="vllm", enable_thinking=False,
        extra_params={"top_k": 10, "guided_json": {"type": "object"}},
    )
    assert captured["payload"]["chat_template_kwargs"]["enable_thinking"] is False
    assert captured["payload"]["guided_json"] == {"type": "object"}


@pytest.mark.asyncio
async def test_openai_generic_reports_unsupported_thinking():
    captured = await _call_and_capture(vendor="openai_compatible", enable_thinking=False)
    assert "enable_thinking" not in captured["payload"]
    assert "chat_template_kwargs" not in captured["payload"]
    report = captured["adaptation"]
    assert report["supported"] is False
    assert report["unsupported"][0]["parameter"] == "enable_thinking"


def test_extra_param_whitelist_and_managed_fields():
    assert validate_extra_params("llama_cpp", {"top_p": 0.9}) == {"top_p": 0.9}
    with pytest.raises(ProviderSpecError):
        validate_extra_params("llama_cpp", {"api_key": "leak"})
    with pytest.raises(ProviderSpecError):
        validate_extra_params("llama_cpp", {"messages": []})
    with pytest.raises(ProviderSpecError):
        validate_extra_params("vllm", {"chat_template_kwargs": {"evil": 1}})
    with pytest.raises(ProviderSpecError):
        validate_extra_params("strata", {"shell": "rm -rf /"})


def test_detect_vendor_and_capabilities():
    assert detect_vendor(base_url="http://llama.cpp:8080/v1") == "llama_cpp"
    assert detect_vendor(base_url="http://vllm:8000/v1") == "vllm"
    assert detect_vendor(base_url="http://strata:9000/v1") == "strata"
    assert detect_vendor(base_url="http://api.openai.com/v1") == "openai_compatible"

    matrix = capabilities_matrix("strata")
    assert matrix["thinking_disable"] == STATUS_VERIFIED
    assert matrix["reasoning_effort"] == STATUS_VERIFIED
    openai_matrix = capabilities_matrix("openai_compatible")
    assert openai_matrix["thinking_disable"] == STATUS_UNSUPPORTED


def test_adapter_rejects_invalid_extra_params_at_construction():
    with pytest.raises(ProviderSpecError):
        VendorAdapter(vendor="vllm", extra_params={"api_key": "x"})


def test_build_request_patch_combines_managed_and_extra():
    patch, report = build_request_patch(
        "strata", enable_thinking=False, reasoning_effort="none",
        extra_params={"top_k": 5},
    )
    assert patch["enable_thinking"] is False
    assert patch["reasoning_effort"] == "none"
    assert patch["top_k"] == 5
    assert report["extra_params"] == ["top_k"]
