"""Runtime HTTP 服务（容器内进程）+ M2 管理客户端入口。

- `/health`、`/ready`：容器健康检查（含已应用配置摘要）；
- `POST /v1/execute`：用本地最新**已验证配置**（applied / last_good）执行一次请求；
  即使 Console 断连也能继续服务（AT-011）；
- `GET /v1/config`、`GET /v1/sessions/{key}`、`GET /v1/control`：本地可观测性；
- lifespan 中按环境变量启动 WSS 管理客户端（注册 / 心跳 / 配置双阶段 / 遥测）。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from runtime.config_store import RuntimeStateStore
from runtime.control_client import RuntimeClientConfig, RuntimeControlClient
from runtime.flash_runner import MappingToolExecutor
from runtime.provider import OpenAICompatibleProvider
from runtime.runner_factory import RunnerFactory
from runtime.test_executor import sanitized_config
from runtime.tool_selector import ToolSelector
from runtime.types import ExecutionMode, RunRequest, ToolSpec

logger = logging.getLogger("flashagent.runtime.service")

RUNTIME_VERSION = "0.1.0"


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


def _control_enabled(store: RuntimeStateStore) -> bool:
    explicit = os.environ.get("FA_CONTROL_ENABLED")
    if explicit is not None:
        return explicit not in {"0", "false", "False", ""}
    if not os.environ.get("FA_CONSOLE_URL"):
        return False
    return bool(os.environ.get("FA_ENROLLMENT_TOKEN") or store.load_credential())


def create_app(
    *,
    store: RuntimeStateStore | None = None,
    client: RuntimeControlClient | None = None,
    state_dir: str | None = None,
) -> FastAPI:
    root = state_dir or os.environ.get("FA_RUNTIME_STATE_DIR", "./var/runtime")
    runtime_store = store or RuntimeStateStore(root)
    control_client = client
    if control_client is None and _control_enabled(runtime_store):
        control_client = RuntimeControlClient(
            RuntimeClientConfig.from_env(), store=runtime_store
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN001, ANN202
        task = None
        if control_client is not None:
            import asyncio

            task = asyncio.create_task(control_client.run_forever(), name="runtime-control")
        app.state.control_task = task
        try:
            yield
        finally:
            if control_client is not None:
                await control_client.stop()
            if task is not None:
                task.cancel()
                try:
                    await task
                except (Exception, BaseException):  # noqa: BLE001
                    pass

    app = FastAPI(title="FlashAgent Runtime", version=RUNTIME_VERSION, lifespan=lifespan)
    app.state.store = runtime_store
    app.state.control_client = control_client

    @app.get("/health")
    def health() -> dict:
        summary = runtime_store.config_summary()
        return {
            "status": "ok",
            "component": "runtime",
            "version": RUNTIME_VERSION,
            "applied_version_id": summary.get("applied_version_id"),
            "last_good_version_id": summary.get("last_good_version_id"),
            "config_loaded": runtime_store.effective_config() is not None,
        }

    @app.get("/ready")
    def ready() -> dict:
        config = runtime_store.effective_config() or {}
        provider_conf = config.get("provider") or {}
        provider_url = provider_conf.get("base_url") or os.environ.get("FA_PROVIDER_BASE_URL", "")
        if not provider_url:
            raise HTTPException(status_code=503, detail="provider 未配置")
        return {
            "status": "ok",
            "runtime_id": (control_client.runtime_id if control_client else "")
            or os.environ.get("FA_RUNTIME_ID", ""),
            "provider": provider_url,
            "runner_mode": (config.get("runner") or {}).get("engine")
            or os.environ.get("FA_RUNNER_MODE", "flash"),
            "applied_version_id": runtime_store.applied_version_id(),
        }

    @app.get("/v1/config")
    def get_config() -> dict:
        return {
            "summary": runtime_store.config_summary(),
            "config": sanitized_config(runtime_store.effective_config()),
            "source": "applied" if runtime_store.applied else (
                "last_good" if runtime_store.last_good else "env"
            ),
        }

    @app.get("/v1/sessions/{session_key}")
    def get_session(session_key: str) -> dict:
        record = runtime_store.get_session(session_key)
        if record is None:
            raise HTTPException(status_code=404, detail="session 不存在")
        return record

    @app.get("/v1/control")
    def control_status() -> dict:
        if control_client is None:
            return {"enabled": False}
        return {"enabled": True, **control_client.snapshot()}

    @app.post("/v1/execute")
    async def execute(
        payload: ExecuteRequest,
        request: Request,
        x_runtime_token: str | None = Header(default=None),
    ):
        token = _internal_token()
        if token and x_runtime_token != token:
            raise HTTPException(status_code=401, detail="runtime token 无效")
        config = runtime_store.effective_config() or {}
        provider_conf = config.get("provider") or {}
        base_url = provider_conf.get("base_url") or os.environ.get(
            "FA_PROVIDER_BASE_URL", "http://mock-llm:8090/v1"
        )
        model = provider_conf.get("model") or os.environ.get("FA_PROVIDER_MODEL", "mock-small")
        runner_conf = config.get("runner") or {}
        provider = OpenAICompatibleProvider(
            base_url=base_url,
            model=model,
            api_key=provider_conf.get("api_key") or os.environ.get("FA_PROVIDER_API_KEY", ""),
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
                selector=ToolSelector(
                    read_only_only=os.environ.get("FA_ALLOW_WRITE_TOOLS") != "1",
                    denied=(config.get("tools") or {}).get("denied") or (),
                    authorized=(config.get("tools") or {}).get("allowed") or None,
                ),
                engine=runner_conf.get("engine") or os.environ.get("FA_RUNNER_MODE", "flash"),
            )
            result = await factory.run(
                RunRequest(
                    messages=payload.messages,
                    mode=payload.mode,
                    tool_specs=specs,
                    max_model_calls=payload.max_model_calls
                    or runner_conf.get("max_model_calls"),
                    max_tool_rounds=payload.max_tool_rounds or runner_conf.get("max_tool_rounds"),
                    max_recovery_calls=runner_conf.get("max_recovery_calls", 0),
                    temperature=float(provider_conf.get("temperature", 0.2)),
                    max_tokens=int(provider_conf.get("max_tokens", 1024)),
                    session_key=payload.session_key,
                    timeout_seconds=payload.timeout_seconds,
                )
            )
        finally:
            await provider.aclose()
        trace = result.trace
        runtime_store.record_execution(
            model_calls=trace.model_calls,
            tool_rounds=trace.tool_rounds,
            ttft_ms=trace.ttft_ms,
            ttfv_ms=trace.ttfv_ms,
            total_ms=trace.total_ms,
            success=result.succeeded,
            recovery_calls=trace.recovery_calls,
        )
        if payload.session_key:
            runtime_store.append_session_turn(
                payload.session_key,
                [
                    *payload.messages[-1:],
                    {"role": "assistant", "content": result.final_content or ""},
                ],
            )
        return result.as_dict()

    return app


app = create_app()
