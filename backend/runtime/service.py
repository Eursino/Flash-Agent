"""Runtime HTTP 服务（C-01 容器内进程 + M2 管理客户端的落地入口）。

M1 只提供：
- `/health`、`/ready`：容器健康检查；
- `POST /v1/execute`：用 flash Runner 执行一次请求（内部/测试用途，需 X-Runtime-Token）。

WSS 控制通道、配置应用、指标上报在 M2 实现（RT-003~006）。
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.runner_factory import RunnerFactory
from runtime.provider import OpenAICompatibleProvider
from runtime.tool_selector import ToolSelector
from runtime.types import ExecutionMode, RunRequest, ToolSpec

app = FastAPI(title="FlashAgent Runtime", version="0.1.0")


class ExecuteRequest(BaseModel):
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=200)
    mode: ExecutionMode = ExecutionMode.FAST_TOOL
    tools: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    max_model_calls: int | None = Field(default=None, ge=1, le=64)
    max_tool_rounds: int | None = Field(default=None, ge=0, le=16)
    session_key: str = Field(default="", max_length=128)
    timeout_seconds: float = Field(default=60.0, gt=0, le=600)


def _internal_token() -> str:
    return os.environ.get("FA_RUNTIME_INTERNAL_TOKEN", "")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "component": "runtime", "version": "0.1.0"}


@app.get("/ready")
def ready() -> dict:
    provider_url = os.environ.get("FA_PROVIDER_BASE_URL", "")
    if not provider_url:
        raise HTTPException(status_code=503, detail="provider 未配置")
    return {
        "status": "ok",
        "runtime_id": os.environ.get("FA_RUNTIME_ID", ""),
        "provider": provider_url,
        "runner_mode": os.environ.get("FA_RUNNER_MODE", "flash"),
    }


@app.post("/v1/execute")
async def execute(payload: ExecuteRequest, x_runtime_token: str | None = Header(default=None)):
    token = _internal_token()
    if token and x_runtime_token != token:
        raise HTTPException(status_code=401, detail="runtime token 无效")

    provider = OpenAICompatibleProvider(
        base_url=os.environ.get("FA_PROVIDER_BASE_URL", "http://mock-llm:8090/v1"),
        model=os.environ.get("FA_PROVIDER_MODEL", "mock-small"),
        api_key=os.environ.get("FA_PROVIDER_API_KEY", ""),
        timeout_seconds=payload.timeout_seconds,
    )
    specs = [
        ToolSpec(
            name=item.get("name", ""),
            description=item.get("description", ""),
            parameters=item.get("parameters") or {"type": "object", "properties": {}},
            read_only=bool(item.get("read_only", True)),
        )
        for item in payload.tools
        if item.get("name")
    ]
    try:
        factory = RunnerFactory(
            provider=provider,
            tool_executor=MappingToolExecutor({}),
            selector=ToolSelector(read_only_only=os.environ.get("FA_ALLOW_WRITE_TOOLS") != "1"),
            engine=os.environ.get("FA_RUNNER_MODE", "flash"),
        )
        result = await factory.run(
            RunRequest(
                messages=payload.messages,
                mode=payload.mode,
                tool_specs=specs,
                max_model_calls=payload.max_model_calls,
                max_tool_rounds=payload.max_tool_rounds,
                session_key=payload.session_key,
                timeout_seconds=payload.timeout_seconds,
            )
        )
    finally:
        await provider.aclose()
    return result.as_dict()
