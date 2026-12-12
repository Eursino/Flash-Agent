"""FR-013：Dry Run 与 flash / native 对比执行的效果级验收。

审计教训（G-15/G-16）是「接口存在 ≠ 效果成立」，所以本文件的断言全部落在**真实
副作用**上：

- Dry Run：真实 mock-mcp 的**写调用计数必须为 0**（`app.state.tickets` 为空）、
  效果账本 `effects.json` 不得出现写条目；只读工具必须**真的**打到 MCP 并拿到数据；
- 非 Dry Run 的对照组：同一请求会挂在风险级审批（`approval_required`）—— 用来
  证明 Dry Run 的「没有写」是 mock 层拦住的，而不是「被审批闸门挡住」的假象；
- 对比执行：同一任务真的跑了两遍（两个引擎各一次 run），flash 的 model_calls /
  elapsed_ms 是实际值；native 不可用时必须如实降级，**不得**回填 flash 成绩。

端到端用真实 Runtime app（uvicorn）+ 真实 HTTP mock-llm / mock-mcp，不是进程内桩。
"""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from mocks import mock_llm, mock_mcp
from runtime.comparison import (
    ComparisonError,
    compare_engines,
    normalize_engines,
)
from runtime.config_store import RuntimeStateStore
from runtime.dry_run import DryRunStats, DryRunToolExecutor, is_dry_run_result
from runtime.service import create_app as create_runtime_app
from runtime.types import (
    BudgetSnapshot,
    ExecutionMode,
    RunRequest,
    RunResult,
    StopReason,
    TerminationState,
    ToolCall,
    ToolResult,
    TraceMetrics,
)

RUNTIME_TOKEN = "fr013-runtime-token"

READ_TOOL: dict[str, Any] = {
    "name": "search_docs",
    "description": "在知识库中搜索文档（只读）",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    "read_only": True,
    "risk_level": "read_only",
}
WRITE_TOOL: dict[str, Any] = {
    "name": "create_ticket",
    "description": "创建工单（业务写）",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
    "read_only": False,
    "risk_level": "business_write",
}


# ---------------------------------------------------------------------------
# 真实 HTTP 服务夹具
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = _free_port()
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning",
            lifespan="off", access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(), name=f"uvicorn-{self.port}")
        for _ in range(400):
            if self._server.started:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError(f"uvicorn 启动超时（port={self.port}）")

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self._server = None
        self._task = None


@dataclass
class _Stack:
    llm: _Server
    mcp: _Server
    runtime: _Server
    state_dir: Path

    async def execute(self, body: dict[str, Any], *, timeout: float = 30.0) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(
                f"{self.runtime.url}/v1/execute", json=body,
                headers={"X-Runtime-Token": RUNTIME_TOKEN},
            )

    async def compare(self, body: dict[str, Any], *, timeout: float = 60.0) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(
                f"{self.runtime.url}/v1/compare", json=body,
                headers={"X-Runtime-Token": RUNTIME_TOKEN},
            )


@pytest.fixture()
async def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}

    llm = _Server(mock_llm.app)
    mcp = _Server(mock_mcp.app)
    await llm.start()
    await mcp.start()

    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.setenv("FA_MOCK_MCP_URL", f"{mcp.url}/mcp")
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")

    state_dir = tmp_path / "runtime"
    store = RuntimeStateStore(state_dir)
    store.apply_config(
        version_id="v-fr013", version_no=1, sha256="0" * 64, change_class="hot_reload",
        body={
            "schema_version": "1.0",
            "provider": {"base_url": f"{llm.url}/v1", "model": "mock-small"},
            "runner": {
                "engine": "flash", "mode": "fast_tool", "max_model_calls": 3,
                "max_tool_rounds": 2, "max_recovery_calls": 0,
            },
        },
    )
    app = create_runtime_app(store=store, client=None, state_dir=str(state_dir),
                            enable_channels=False)
    runtime = _Server(app)
    await runtime.start()
    try:
        yield _Stack(llm=llm, mcp=mcp, runtime=runtime, state_dir=state_dir)
    finally:
        await runtime.stop()
        await llm.stop()
        await mcp.stop()


# ---------------------------------------------------------------------------
# 0. 执行层本体：mock 内容必须自述「模拟 + 无副作用」，且写工具绝不落到 inner
# ---------------------------------------------------------------------------
class _CountingInner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, call: ToolCall) -> ToolResult:
        self.calls.append(call.name)
        return ToolResult(call_id=call.id, name=call.name, content="real")


@pytest.mark.asyncio
async def test_dry_run_executor_mocks_write_content_and_never_calls_inner() -> None:
    inner = _CountingInner()
    stats = DryRunStats()
    # BLOCKER-1：白名单是「已被证明只读」的工具；写/未知一律 mock（fail-closed）。
    executor = DryRunToolExecutor(inner, read_tools={"search_docs"}, stats=stats)

    write_result = await executor.execute(
        ToolCall(id="call-1", name="create_ticket", arguments={"title": "x"})
    )
    payload = json.loads(write_result.content)
    assert write_result.is_error is False
    assert payload["dry_run"] is True
    assert payload["side_effects"] == "suppressed"
    assert payload["tool"] == "create_ticket"
    assert payload["arguments"] == {"title": "x"}
    assert inner.calls == [], "Dry Run 的写工具绝不能落到真实执行器"
    assert is_dry_run_result(write_result) is True

    read_result = await executor.execute(ToolCall(id="call-2", name="search_docs"))
    assert read_result.content == "real"  # 只读工具真实执行
    assert inner.calls == ["search_docs"]
    summary = stats.as_dict()
    assert summary["mocked_write_calls"] == 1
    assert summary["real_read_calls"] == 1
    assert summary["real_tools"] == ["search_docs"]


# ---------------------------------------------------------------------------
# 1. Dry Run：写工具 Mock（0 副作用）/ 只读工具真实执行
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dry_run_mocks_writes_and_really_executes_reads(stack: _Stack) -> None:
    mock_llm.app.state.tool_override = "create_ticket"
    write_body = {
        "messages": [{"role": "user", "content": "帮我建一个工单"}],
        "mode": "fast_tool",
        "tools": [WRITE_TOOL, READ_TOOL],
        "max_model_calls": 3,
        "max_tool_rounds": 2,
        "timeout_seconds": 20,
        "dry_run": True,
    }
    response = await stack.execute(write_body)
    assert response.status_code == 200, response.text
    data = response.json()

    # (a) 执行记录标记 dry_run，且给出实测计数
    assert data["metadata"]["dry_run"] is True
    summary = data["metadata"]["dry_run_summary"]
    assert summary["mocked_write_calls"] == 1
    assert summary["real_read_calls"] == 0
    assert summary["mocked_tools"] == ["create_ticket"]
    assert summary["side_effects"] == "suppressed"

    # (b) 业务系统效果 = 0：MCP 没有收到任何写调用，工单表为空
    mcp_calls = [item["name"] for item in mock_mcp.app.state.calls]
    assert "create_ticket" not in mcp_calls, f"Dry Run 的写工具真的出网了：{mcp_calls}"
    assert mock_mcp.app.state.tickets == {}, "Dry Run 产生了真实业务写"

    # (c) 工具结果不是错误（模型看到「调用成功但被模拟」），且只调用了 mock 的写工具
    assert data["tool_results"], data
    write_result = data["tool_results"][0]
    assert write_result["name"] == "create_ticket"
    assert write_result["is_error"] is False
    assert write_result["error_code"] is None
    assert data["tools_used"] == ["create_ticket"]

    # (d) 效果账本不得留下写条目（没有副作用可记，也不允许阻塞后续真实执行）
    ledger_path = stack.state_dir / "effects.json"
    if ledger_path.exists():
        entries = json.loads(ledger_path.read_text(encoding="utf-8")).get("entries") or {}
        assert entries == {}, f"Dry Run 往效果账本写了条目：{entries}"

    # (e) 只读工具：Dry Run 下必须真实执行（拿到真实 MCP 数据）
    mock_llm.app.state.tool_override = "search_docs"
    read_body = {**write_body}
    read_response = await stack.execute(read_body)
    assert read_response.status_code == 200, read_response.text
    read_data = read_response.json()
    read_summary = read_data["metadata"]["dry_run_summary"]
    assert read_summary["real_read_calls"] == 1
    assert read_summary["mocked_write_calls"] == 0
    assert "search_docs" in [item["name"] for item in mock_mcp.app.state.calls]
    assert read_data["tool_results"][0]["name"] == "search_docs"
    assert read_data["tool_results"][0]["is_error"] is False


@pytest.mark.asyncio
async def test_dry_run_is_not_an_approval_suspension(stack: _Stack) -> None:
    """对照组：非 Dry Run 的同一请求挂在审批；Dry Run 则必须走到完成。"""
    mock_llm.app.state.tool_override = "create_ticket"
    body = {
        "messages": [{"role": "user", "content": "帮我建一个工单"}],
        "mode": "fast_tool",
        "tools": [WRITE_TOOL],
        "max_model_calls": 3,
        "max_tool_rounds": 2,
        "timeout_seconds": 20,
    }
    gated = (await stack.execute(body)).json()
    assert gated["stop_reason"] == "approval_required"
    assert gated["pending_tool_calls"], "非 Dry Run 的业务写必须挂起待审批"
    assert mock_mcp.app.state.tickets == {}

    dry = (await stack.execute({**body, "dry_run": True})).json()
    assert dry["stop_reason"] == "completed", dry
    assert dry["pending_tool_calls"] == []
    assert dry["metadata"]["dry_run_summary"]["mocked_write_calls"] == 1
    assert mock_mcp.app.state.tickets == {}, "Dry Run 仍然写入了业务系统"


# ---------------------------------------------------------------------------
# 2. flash vs native 对比执行（真实两遍 run）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_compare_executes_both_engines_or_degrades_honestly(stack: _Stack) -> None:
    mock_llm.app.state.tool_override = "search_docs"
    body = {
        "messages": [{"role": "user", "content": "查一下合同模板"}],
        "mode": "fast_tool",
        "tools": [READ_TOOL],
        "max_model_calls": 3,
        "max_tool_rounds": 2,
        "timeout_seconds": 30,
        "engines": ["flash", "native"],
    }
    response = await stack.compare(body)
    assert response.status_code == 200, response.text
    data = response.json()

    runs = {item["engine"]: item for item in data["runs"]}
    assert set(runs) == {"flash", "native"}, data
    flash = runs["flash"]
    assert flash["available"] is True
    assert flash["succeeded"] is True
    assert flash["model_calls"] >= 1, "flash 的 model_calls 必须是实际计数"
    assert flash["elapsed_ms"] >= 0
    assert flash["tools_used"] == ["search_docs"]
    assert flash["final_content"]["chars"] > 0
    # drip run 默认 Dry Run：对比不应产生真实业务写
    assert data["dry_run"] is True
    assert mock_mcp.app.state.tickets == {}

    native = runs["native"]
    if native["available"] and native["state"] is not None:
        # native 真的跑起来了：两侧计数与延迟都在，差异表必须有 native 一项
        assert native["model_calls"] is not None
        assert "native" in data["differences"]
        assert data["differences"]["native"]["comparable"] is True
        assert data["differences"]["native"]["baseline"] == "flash"
    else:
        # native 不可用：如实降级、给出原因、绝不用 flash 成绩冒充
        assert native["degraded_reason"], f"native 不可用却没有说明原因：{native}"
        assert native["model_calls"] is None
        assert native["state"] is None
        assert data["degraded"], data
        assert data["degraded"][0]["engine"] == "native"
        assert data["differences"]["native"]["comparable"] is False

    # 同任务口径：两次执行共用同一 prompt / mode / 工具面
    # 工具面 = 请求声明的 1 个只读工具 + 内置 local_exec（t_a7e0a397，两个引擎相同，
    # 因此差异表仍是同口径比较；dry_run 下写类工具被 mock，不会真的执行命令）
    assert data["task"]["mode"] == "fast_tool"
    assert data["task"]["tool_specs"] == 2
    assert data["task"]["prompt_sha256_12"]
    # flash 那次是真实请求（mock-llm 必须收到）
    assert len(mock_llm.app.state.requests) >= 1


@pytest.mark.asyncio
async def test_compare_rejects_unknown_engine_at_api_boundary(stack: _Stack) -> None:
    body = {
        "messages": [{"role": "user", "content": "hi"}],
        "engines": ["flash", "llama_guard"],
        "dry_run": True,
    }
    response = await stack.compare(body)
    assert response.status_code == 400, response.text
    assert "llama_guard" in response.text


# ---------------------------------------------------------------------------
# 3. 对比底座：不回退、差异口径、降级可见
# ---------------------------------------------------------------------------
class _FakeFactory:
    """记录每次调用参数的 RunnerFactory 替身（对比语义要用替身才能确定性断言）。"""

    def __init__(self, results: dict[str, RunResult], unavailable: set[str] | None = None,
                 delays: dict[str, float] | None = None) -> None:
        self.results = results
        self.unavailable = unavailable or set()
        self.delays = delays or {}
        self.calls: list[tuple[str, bool]] = []

    async def run(self, request: RunRequest, *, engine: str | None = None,
                  allow_fallback: bool = True) -> RunResult:
        self.calls.append((str(engine), allow_fallback))
        assert allow_fallback is False, "对比执行绝不能回退（会拿 flash 成绩冒充 native）"
        if engine in self.unavailable:
            from runtime.compat.nanobot_adapter import RunnerUnavailable

            raise RunnerUnavailable(f"{engine} 未安装")
        delay = self.delays.get(str(engine))
        if delay:
            await asyncio.sleep(delay)
        return self.results[str(engine)]


def _result(*, engine: str, model_calls: int, total_ms: int, content: str,
            tools: list[str] | None = None) -> RunResult:
    return RunResult(
        state=TerminationState.COMPLETED,
        stop_reason=StopReason.COMPLETED,
        final_content=content,
        messages=[],
        mode=ExecutionMode.FAST_TOOL,
        trace=TraceMetrics(model_calls=model_calls, total_ms=total_ms, tool_rounds=1),
        budget=BudgetSnapshot(model_calls_used=model_calls, model_calls_limit=3),
        tools_used=tools or ["search_docs"],
        engine=engine,
    )


@pytest.mark.asyncio
async def test_compare_engines_reports_actual_deltas_and_degradation() -> None:
    factory = _FakeFactory(
        {
            "flash": _result(engine="flash", model_calls=2, total_ms=120, content="答案 A"),
            "native": _result(engine="native", model_calls=3, total_ms=250, content="答案 B"),
        },
        delays={"flash": 0.02, "native": 0.12},
    )
    request = RunRequest(messages=[{"role": "user", "content": "同一任务"}])
    comparison = await compare_engines(factory, request, engines=["flash", "native"], dry_run=True)
    summary = comparison.summary()

    assert factory.calls == [("flash", False), ("native", False)]
    diff = summary["differences"]["native"]
    assert diff["comparable"] is True
    assert diff["model_calls_delta"] == 1
    assert diff["tool_rounds_delta"] == 0
    assert diff["elapsed_ms_delta"] >= 50  # native 实际更慢（墙钟差）
    assert diff["same_final_content"] is False
    assert diff["same_tools_used"] is True
    assert summary["degraded"] == []
    assert comparison.primary_result() is not None
    assert comparison.primary_result().engine == "flash"  # type: ignore[union-attr]

    degraded_factory = _FakeFactory(
        {"flash": _result(engine="flash", model_calls=1, total_ms=50, content="只有 flash")},
        unavailable={"native"},
    )
    degraded = await compare_engines(
        degraded_factory, request, engines=["flash", "native"], dry_run=True
    )
    degraded_summary = degraded.summary()
    native_run = next(item for item in degraded_summary["runs"] if item["engine"] == "native")
    assert native_run["available"] is False
    assert native_run["degraded_reason"].startswith("native 未安装")
    assert native_run["model_calls"] is None
    assert degraded_summary["degraded"] == [
        {"engine": "native", "reason": "native 未安装"}
    ]
    assert degraded_summary["differences"]["native"]["comparable"] is False


def test_normalize_engines_rejects_unknown_and_dedupes() -> None:
    assert normalize_engines(None) == ["flash", "native"]
    assert normalize_engines(["native", "flash", "native"]) == ["native", "flash"]
    with pytest.raises(ComparisonError):
        normalize_engines(["flash", "llama_guard"])
