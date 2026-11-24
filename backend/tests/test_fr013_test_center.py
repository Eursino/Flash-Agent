"""FR-013 测试中心契约：``dry_run`` / ``compare_engines`` 从 API 到 Runtime 全链路。

审计缺口说的是「无对应 API/UI 入口」，所以这里断言的是**入口真的把选项送到了执行端**：

1. ``POST /api/v1/runtimes/{id}/tests`` 接受 ``dry_run`` / ``compare_engines``，落库到
   ``fa_test_runs.request_json``（幂等重放也能读回来）；
2. 控制面 ``_collect_tests`` 下发的控制消息里带这两个字段（Console→Runtime 契约）；
3. Runtime 侧 ``RuntimeTestExecutor`` 真的按 Dry Run 执行：写工具 Mock（业务系统 0 写）、
   只读工具真实执行，并把 ``dry_run`` / ``comparison`` 写回结果；
4. 未知引擎在 API 边界就被拒（不静默丢弃，避免"以为对比了 native"）。
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from console.control.plane import ControlPlane
from console.db.models import Runtime
from console.services import test_service
from mocks import mock_llm, mock_mcp
from runtime.config_store import RuntimeStateStore
from runtime.test_executor import RuntimeTestExecutor
from shared.protocols.config_schema import default_runtime_config

READ_TOOL = {
    "name": "search_docs",
    "description": "检索文档（只读）",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    "read_only": True,
}
WRITE_TOOL = {
    "name": "create_ticket",
    "description": "创建工单（业务写）",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
    "read_only": False,
}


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
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                log_level="warning", lifespan="off", access_log=False)
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(), name=f"uvicorn-{self.port}")
        for _ in range(400):
            if self._server.started:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError("uvicorn 启动超时")

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()


def make_runtime(app, name: str = "rt-fr013") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=f"{name}-{runtime_id[:8]}",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            )
        )
        db.commit()
    return runtime_id


# ---------------------------------------------------------------------------
# 1. Console API：请求契约 + 控制面下发
# ---------------------------------------------------------------------------
def test_test_center_api_accepts_dry_run_and_compare_engines(client, admin_headers) -> None:
    runtime_id = make_runtime(client.app)
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={
            "level": "agent_e2e",
            "mode": "fast_tool",
            "prompt": "同一任务对比两个引擎",
            "timeout_seconds": 20,
            "dry_run": True,
            "compare_engines": ["flash", "native"],
        },
        headers={**admin_headers, "Idempotency-Key": "fr013-contract-key"},
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["request"]["dry_run"] is True
    assert data["request"]["compare_engines"] == ["flash", "native"]

    # 幂等重放：返回同一 Job，选项不丢（不会被"重放"吞成默认值）
    replay = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={
            "level": "agent_e2e",
            "prompt": "同一任务对比两个引擎",
            "dry_run": True,
            "compare_engines": ["flash", "native"],
        },
        headers={**admin_headers, "Idempotency-Key": "fr013-contract-key"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == data["id"]
    assert replay.json()["data"]["request"]["dry_run"] is True


def test_test_center_rejects_unknown_compare_engine(client, admin_headers) -> None:
    runtime_id = make_runtime(client.app)
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={
            "level": "agent_e2e",
            "prompt": "x",
            "compare_engines": ["flash", "llama_guard"],
        },
        headers={**admin_headers, "Idempotency-Key": "fr013-bad-engine"},
    )
    assert response.status_code == 400, response.text
    assert "compare_engines" in response.text


def test_control_plane_dispatches_dry_run_and_compare_engines(app) -> None:
    class _OnlineHub:
        def is_online(self, kind: str, device_id: str) -> bool:
            return True

    runtime_id = make_runtime(app, "rt-fr013-dispatch")
    with app.state.session_factory() as db:
        run, _ = test_service.create_test_run(
            db,
            runtime_id=runtime_id,
            level="agent_e2e",
            mode="fast_tool",
            prompt="下发对比",
            tool_policy="mock_write_tools",
            timeout_seconds=20,
            save_transcript=False,
            idempotency_key="fr013-dispatch-key",
            created_by=None,
            tools=[WRITE_TOOL, READ_TOOL],
            dry_run=True,
            compare_engines=["flash", "native"],
        )
        db.commit()
        run_id = run.id

    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=_OnlineHub())
    with app.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    spec = next(item for item in specs if item.test_run_id == run_id)
    payload = dict(spec.payload)
    assert payload["dry_run"] is True
    assert payload["compare_engines"] == ["flash", "native"]
    assert payload["level"] == "agent_e2e"


# ---------------------------------------------------------------------------
# 2. Runtime 侧执行：Dry Run 与对比执行真的按选项跑
# ---------------------------------------------------------------------------
@pytest.fixture()
async def services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.started_calls = []
    mock_mcp.app.state.tickets = {}

    llm = _Server(mock_llm.app)
    mcp = _Server(mock_mcp.app)
    await llm.start()
    await mcp.start()
    try:
        yield {"llm": llm, "mcp": mcp, "root": tmp_path}
    finally:
        await llm.stop()
        await mcp.stop()


def _executor(root: Path, llm_url: str, mcp_url: str) -> tuple[RuntimeTestExecutor, RuntimeStateStore]:
    from runtime.provider import OpenAICompatibleProvider

    store = RuntimeStateStore(root / "rt")
    body = default_runtime_config()
    body["provider"]["base_url"] = f"{llm_url}/v1"
    body["provider"]["model"] = "mock-small"
    body["runner"].update({"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2})
    # M-02：``allowed=[]`` 是"全部禁止"（fail-closed），本用例要暴露工具 → 显式不限制
    body["tools"]["allowed"] = None
    store.apply_config(
        version_id="v-fr013-tc", version_no=1, sha256="sha-fr013", body=body,
        change_class="hot_reload",
    )

    def factory(config: dict[str, Any], timeout: float):  # noqa: ANN001
        return OpenAICompatibleProvider(
            base_url=f"{llm_url}/v1", model="mock-small", timeout_seconds=timeout
        )

    return (
        RuntimeTestExecutor(store, mcp_url=f"{mcp_url}/mcp", provider_factory=factory),
        store,
    )


@pytest.mark.asyncio
async def test_runtime_test_executor_dry_run_has_no_business_effect(services) -> None:
    executor, store = _executor(services["root"], services["llm"].url, services["mcp"].url)
    payload = await executor.run(
        {
            "level": "agent_e2e",
            "mode": "fast_tool",
            "prompt": "创建工单",
            "tool_policy": "mock_write_tools",
            "tools": [WRITE_TOOL, READ_TOOL],
            "timeout_seconds": 20,
            "test_session_id": "test:rt-fr013:dry",
            "dry_run": True,
        }
    )
    assert payload["dry_run"] is True
    assert payload["dry_run_summary"]["mocked_write_calls"] == 1
    assert payload["dry_run_summary"]["side_effects"] == "suppressed"
    # 业务系统：Dry Run 不得产生任何写
    assert mock_mcp.app.state.tickets == {}
    assert [item["name"] for item in mock_mcp.app.state.started_calls] == []
    # 效果账本：没有真实写，不该有写条目
    ledger = store.root / "effects.json"
    if ledger.exists():
        entries = json.loads(ledger.read_text(encoding="utf-8")).get("entries") or {}
        assert entries == {}
    # 执行记录标记 dry_run（遥测样本上可辨）
    samples = store.peek_metrics()
    assert samples and samples[-1]["dry_run"] is True


@pytest.mark.asyncio
async def test_runtime_test_executor_compare_records_both_engines(services) -> None:
    mock_llm.app.state.tool_override = "search_docs"
    executor, _store = _executor(services["root"], services["llm"].url, services["mcp"].url)
    payload = await executor.run(
        {
            "level": "agent_e2e",
            "mode": "fast_tool",
            "prompt": "检索合同模板",
            "tool_policy": "mock_write_tools",
            "tools": [READ_TOOL, WRITE_TOOL],
            "timeout_seconds": 20,
            "test_session_id": "test:rt-fr013:compare",
            "dry_run": True,
            "compare_engines": ["flash", "native"],
        }
    )
    comparison = payload.get("comparison")
    assert comparison, payload
    runs = {item["engine"]: item for item in comparison["runs"]}
    assert set(runs) == {"flash", "native"}
    assert runs["flash"]["model_calls"] >= 1
    assert runs["flash"]["elapsed_ms"] >= 0
    # 主结论仍来自 flash（payload 的 model_calls 是 flash 那次的实测值）
    assert payload["model_calls"] == runs["flash"]["model_calls"]
    if not runs["native"]["available"] or runs["native"]["state"] is None:
        assert comparison["degraded"], "native 不可用时必须给出降级原因"
        assert runs["native"]["degraded_reason"]
    else:
        assert comparison["differences"]["native"]["comparable"] is True
