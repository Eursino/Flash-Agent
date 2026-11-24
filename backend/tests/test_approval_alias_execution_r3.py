"""审批 R3 MAJOR-N1（安全）：规范化必须贯穿**校验 + 执行双侧**。

审查报告 ``docs/code_review_report_approval_r3.md``（approved=false，R3-N1）：

> 指纹规范化只落校验边界，执行边界仍按原始键名取值 → ``args`` 别名 → 以**空参数**
> 真实写；``tool_call_id`` 别名 → 执行端合成 ``approved-N`` 作幂等键 → 同一审批单 +
> 同一凭据可重复真实写。

因此本文件的断言口径是**效果级**的（不采信状态码/字段自报）：

1. 别名写法重放时，业务系统里落地的参数必须**等于审批参数**（不是 ``{}``）；
2. 别名写法重放同一审批单 + 同一凭据，**不得**增加真实写次数 / privileged 执行次数；
3. ``tool_name`` 别名不得 200 静默丢弃（要么执行、要么明确失败）；
4. 无法规范化（别名冲突 / 参数嵌套过深）→ 403 且零副作用（fail-closed）；
5. 执行端自身（绕过 ``/v1/execute`` 边界直接构造 ``RunRequest``）也必须按规范形态取值，
   ``call_id`` 缺失时用调用自身指纹派生稳定 id（重放不得漂移）。

跑法：

    pytest tests/test_approval_alias_execution_r3.py -q
"""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn

from mocks import mock_llm, mock_mcp
from runtime.approvals import (
    CallFingerprintError,
    canonical_calls,
    issue_approval_credential,
)
from runtime.config_store import RuntimeStateStore
from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.local_tools import clear_local_tools, register_local_tool
from runtime.provider import ScriptedProvider
from runtime.service import create_app as create_runtime_app
from runtime.types import ExecutionMode, ModelCallResponse, RunRequest, Usage

RUNTIME_TOKEN = "r3-alias-runtime-token"
APPROVAL_ID = "appr-r3-alias"
TITLE = "审批通过的标题"


# ---------------------------------------------------------------------------
# 真实进程内 mock 服务（mock_llm / mock_mcp）
# ---------------------------------------------------------------------------
def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class InProcessServer:
    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._app = app
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "InProcessServer":
        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.url}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError(f"服务启动超时: {self.url}")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


@pytest.fixture(scope="module")
def services():
    llm = InProcessServer(mock_llm.app).start()
    mcp = InProcessServer(mock_mcp.app).start()
    try:
        yield {"llm": llm, "mcp": mcp}
    finally:
        mcp.stop()
        llm.stop()


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    """每个用例独立：清空 MCP 账本/调用计数与内置工具注册表，避免跨用例污染。"""
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    clear_local_tools()
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.setenv("FA_APPROVAL_SIGNING_KEY", "r3-alias-signing-key")
    monkeypatch.delenv("FA_ALLOW_WRITE_TOOLS", raising=False)
    yield
    clear_local_tools()


def _build_runtime(tmp_path, services, *, allowed: list[str]):
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-r3-alias", version_no=1, sha256="c", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2},
            "provider": {"base_url": f"{services['llm'].url}/v1", "model": "mock-small"},
            "tools": {"allowed": allowed, "denied": []},
        },
    )
    app = create_runtime_app(
        store=store, state_dir=str(tmp_path / "rt"), enable_channels=False
    )
    return store, app


def _mcp_calls() -> list[str]:
    return [call["name"] for call in mock_mcp.app.state.calls]


def _titles() -> list[str]:
    return [str(item.get("title")) for item in mock_mcp.app.state.tickets.values()]


CREATE_TICKET = {
    "name": "create_ticket",
    "description": "创建工单",
    "read_only": False,
    "risk_level": "business_write",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
}


async def _pending_calls(api: httpx.AsyncClient, base: dict[str, Any], headers: dict[str, str]):
    """先跑一次真实 ``/v1/execute`` 拿到待审批调用（真实模型/真实 MCP 的工具 Schema）。"""
    first = await api.post("/v1/execute", json=base, headers=headers)
    assert first.status_code == 200, first.text
    raw = first.json()
    assert raw["approval_required"] is True, raw
    pending = raw["pending_tool_calls"]
    assert [item["name"] for item in pending] == ["create_ticket"], pending
    assert _mcp_calls() == [], _mcp_calls()
    return pending


def _approved_body(
    base: dict[str, Any], calls: list[dict[str, Any]], credential: str
) -> dict[str, Any]:
    return {
        **base,
        "approved_tool_calls": calls,
        "approval_id": APPROVAL_ID,
        "approval_credential": credential,
    }


# ---------------------------------------------------------------------------
# 1. 效果级：args / tool_name / tool_call_id 别名重放（R3 3.5 / 3.6 / 10.1）
# ---------------------------------------------------------------------------
async def test_args_alias_replay_executes_approved_arguments(
    services, monkeypatch, tmp_path
):
    """3.5：``args`` 别名必须按**审批参数**执行，绝不允许空参数真实写。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    base = {
        "messages": [{"role": "user", "content": "建个工单"}],
        "tools": [CREATE_TICKET],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime"
        ) as api:
            pending = await _pending_calls(api, base, headers)
            # 真实审批单形态：参数在 ``arguments`` 里（pending 由 pending_tool_payload 固化）
            call = {"id": pending[0]["id"], "name": pending[0]["name"],
                    "arguments": dict(pending[0]["arguments"])}
            credential = issue_approval_credential(APPROVAL_ID, [call])
            aliased = [{"id": call["id"], "name": call["name"], "args": dict(call["arguments"])}]
            response = await api.post(
                "/v1/execute", json=_approved_body(base, aliased, credential), headers=headers
            )
            assert response.status_code == 200, response.text
            # 效果断言：真实写恰好一次，且落库参数 == 审批参数（不是空标题）
            assert _mcp_calls() == ["create_ticket"], _mcp_calls()
            assert _titles() == [str(call["arguments"]["title"])], _titles()


async def test_tool_name_alias_replay_executes_normally(services, monkeypatch, tmp_path):
    """3.6：``tool_name`` 别名不得 200 静默丢弃 —— 必须真的执行且参数一致。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    base = {
        "messages": [{"role": "user", "content": "建个工单"}],
        "tools": [CREATE_TICKET],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime"
        ) as api:
            await _pending_calls(api, base, headers)
            call = {"call_id": "call-approved-2", "name": "create_ticket",
                    "arguments": {"title": TITLE}}
            credential = issue_approval_credential(APPROVAL_ID, [call])
            aliased = [{"tool_call_id": call["call_id"], "tool_name": "create_ticket",
                        "args": dict(call["arguments"])}]
            response = await api.post(
                "/v1/execute", json=_approved_body(base, aliased, credential), headers=headers
            )
            assert response.status_code == 200, response.text
            assert _mcp_calls() == ["create_ticket"], _mcp_calls()
            assert _titles() == [TITLE], _titles()


async def test_tool_call_id_alias_replay_is_idempotent(services, monkeypatch, tmp_path):
    """10.0 + 10.1：同一审批单 + 同一凭据，换 ``tool_call_id`` 别名不得产生第二次真实写。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    base = {
        "messages": [{"role": "user", "content": "建个工单"}],
        "tools": [CREATE_TICKET],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime"
        ) as api:
            pending = await _pending_calls(api, base, headers)
            credential = issue_approval_credential(APPROVAL_ID, pending)
            first = await api.post(
                "/v1/execute", json=_approved_body(base, pending, credential), headers=headers
            )
            assert first.status_code == 200, first.text
            after_first = len(mock_mcp.app.state.tickets)
            assert after_first == 1, _titles()
            calls_after_first = list(_mcp_calls())

            # 10.0：原样重放（同凭据、同 call_id）→ 效果账本幂等
            again = await api.post(
                "/v1/execute", json=_approved_body(base, pending, credential), headers=headers
            )
            assert again.status_code == 200
            assert len(mock_mcp.app.state.tickets) == after_first, _titles()

            # 10.1：把 call_id 换成 tool_call_id 别名再重放一次 —— 不得第二次真实写
            aliased = [{"tool_call_id": pending[0]["id"], "name": pending[0]["name"],
                        "args": dict(pending[0]["arguments"])}]
            second = await api.post(
                "/v1/execute", json=_approved_body(base, aliased, credential), headers=headers
            )
            assert second.status_code == 200, second.text
            assert len(mock_mcp.app.state.tickets) == after_first, _titles()
            assert _mcp_calls() == calls_after_first, _mcp_calls()


async def test_privileged_call_alias_replay_executes_once(services, monkeypatch, tmp_path):
    """10.2：privileged 内置工具的同一审批单重放（别名 id）不得执行两次。"""
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    executed: list[dict[str, Any]] = []

    def handler(arguments: dict[str, Any]) -> dict[str, Any]:
        executed.append(dict(arguments))
        return {"ok": True}

    register_local_tool(
        "local_exec", handler, description="高危本地执行", read_only=False,
        risk_level="privileged",
    )
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "local_exec"
    _store, app = _build_runtime(tmp_path, services, allowed=["local_exec"])
    base = {
        "messages": [{"role": "user", "content": "清理临时目录"}],
        "tools": [{"name": "local_exec", "description": "高危", "read_only": False,
                   "risk_level": "privileged"}],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime"
        ) as api:
            first = await api.post("/v1/execute", json=base, headers=headers)
            pending = first.json()["pending_tool_calls"]
            assert [item["name"] for item in pending] == ["local_exec"], pending
            assert executed == []
            credential = issue_approval_credential(APPROVAL_ID, pending)
            done = await api.post(
                "/v1/execute", json=_approved_body(base, pending, credential), headers=headers
            )
            assert done.status_code == 200, done.text
            after_first = len(executed)
            assert after_first == 1, executed

            aliased = [{"tool_call_id": pending[0]["id"], "name": pending[0]["name"],
                        "arguments": dict(pending[0]["arguments"])}]
            replay = await api.post(
                "/v1/execute", json=_approved_body(base, aliased, credential), headers=headers
            )
            assert replay.status_code == 200, replay.text
            assert len(executed) == after_first, executed


# ---------------------------------------------------------------------------
# 2. fail-closed：无法规范化 → 403 且零副作用
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "make_calls",
    [
        pytest.param(
            lambda: [{"id": "c1", "call_id": "c2", "name": "create_ticket",
                      "arguments": {"title": TITLE}}],
            id="id-call_id-conflict",
        ),
        pytest.param(
            lambda: [{"name": "create_ticket", "args": {"title": TITLE},
                      "arguments": {"title": "被篡改的标题"}}],
            id="args-arguments-conflict",
        ),
        pytest.param(
            lambda: [{"id": "c1", "name": "create_ticket", "arguments": _deep_object(40)}],
            id="arguments-too-deep",
        ),
    ],
)
async def test_unbounded_or_conflicting_calls_fail_closed(
    services, monkeypatch, tmp_path, make_calls
):
    """别名冲突 / 参数嵌套过深 → 无法规范化 → 403 且 MCP 零调用零工单。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    base = {
        "messages": [{"role": "user", "content": "建个工单"}],
        "tools": [CREATE_TICKET],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime"
        ) as api:
            pending = await _pending_calls(api, base, headers)
            # 凭据签不出来（无法规范化）→ 用一个合法审批单的凭据来证明「拒绝不是靠凭据失效」
            credential = issue_approval_credential(APPROVAL_ID, pending)
            response = await api.post(
                "/v1/execute", json=_approved_body(base, make_calls(), credential),
                headers=headers,
            )
            assert response.status_code in (403, 422), response.text
            assert _mcp_calls() == [], _mcp_calls()
            assert mock_mcp.app.state.tickets == {}


# ---------------------------------------------------------------------------
# 3. 单元级：规范化矩阵 + 执行端独立断言（纵深防御）
# ---------------------------------------------------------------------------
def _deep_object(depth: int) -> dict[str, Any]:
    node: dict[str, Any] = {"leaf": "x"}
    for _ in range(depth):
        node = {"nested": node}
    return node


def test_canonical_calls_normalizes_every_alias_and_is_idempotent():
    """一批调用全部归一成 ``{name, call_id, arguments}``；再归一一次结果不变。"""
    calls = [
        {"tool_name": "create_ticket", "tool_call_id": "c1", "args": {"b": 1, "a": 2}},
        {"name": "create_ticket", "id": "c2",
         "arguments": {"a": {"y": 1, "x": 2}, "b": [1, 2]}},
    ]
    canonical = canonical_calls(calls)
    assert canonical == [
        {"name": "create_ticket", "call_id": "c1", "arguments": {"a": 2, "b": 1}},
        {"name": "create_ticket", "call_id": "c2",
         "arguments": {"a": {"x": 2, "y": 1}, "b": [1, 2]}},
    ]
    assert canonical_calls(canonical) == canonical


def test_canonical_calls_fail_closed_on_untrusted_entries():
    with pytest.raises(CallFingerprintError):
        canonical_calls(["create_ticket"])  # 非对象
    with pytest.raises(CallFingerprintError):
        canonical_calls([{"id": "c1", "call_id": "c2", "name": "t", "arguments": {}}])
    with pytest.raises(CallFingerprintError):
        canonical_calls([{"name": "t", "arguments": _deep_object(40)}])


async def test_runner_replay_reads_canonical_arguments_not_raw_keys():
    """执行端（绕过 ``/v1/execute`` 边界）也必须按规范形态取值。

    直接构造带**别名键**的 ``RunRequest.approved_tool_calls``（模拟其它内部调用方），
    断言执行器拿到的是审批参数、``call_id`` 是审批单里的原值。
    """
    recorded: list[tuple[str, dict[str, Any], str]] = []

    def handler(arguments: dict[str, Any]) -> str:
        recorded.append(("create_ticket", dict(arguments), "called"))
        return '{"ticket_id": "T-1"}'

    runner = FlashRunner(
        ScriptedProvider([
            ModelCallResponse(content="完成", usage=Usage(prompt_tokens=1, completion_tokens=1))
        ]),
        tool_executor=MappingToolExecutor({"create_ticket": handler}),
    )
    request = RunRequest(
        messages=[{"role": "user", "content": "建个工单"}],
        mode=ExecutionMode.FAST_TOOL,
        tool_specs=[],
        max_model_calls=2,
        max_tool_rounds=1,
        approved_tool_calls=[
            {"tool_call_id": "call-A", "tool_name": "create_ticket", "args": {"title": TITLE}}
        ],
    )
    result = await runner.run(request)
    assert recorded == [("create_ticket", {"title": TITLE}, "called")], recorded
    assert [item.call_id for item in result.tool_results] == ["call-A"]
    assert result.tool_results[0].is_error is False


async def test_runner_replay_without_call_id_uses_stable_id():
    """``call_id`` 缺失 → 用调用自身指纹派生稳定 id（两次重放不得漂移）。"""
    recorded: list[dict[str, Any]] = []

    def handler(arguments: dict[str, Any]) -> str:
        recorded.append(dict(arguments))
        return '{"ticket_id": "T-1"}'

    def make_request() -> RunRequest:
        return RunRequest(
            messages=[{"role": "user", "content": "建个工单"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[],
            max_model_calls=2,
            max_tool_rounds=1,
            approved_tool_calls=[{"name": "create_ticket", "arguments": {"title": TITLE}}],
        )

    call_ids: list[str] = []
    for _ in range(2):
        runner = FlashRunner(
            ScriptedProvider([
                ModelCallResponse(content="完成", usage=Usage(prompt_tokens=1, completion_tokens=1))
            ]),
            tool_executor=MappingToolExecutor({"create_ticket": handler}),
        )
        result = await runner.run(make_request())
        call_ids.append(result.tool_results[0].call_id)
    assert call_ids[0] == call_ids[1]
    assert call_ids[0].startswith("approved-")
    assert recorded == [{"title": TITLE}, {"title": TITLE}]


async def test_runner_replay_refuses_uncanonicalizable_call_without_executing():
    """执行端遇到无法规范化的已批准调用 → 不执行、如实报错（不静默丢弃/不空参执行）。"""
    recorded: list[Any] = []

    def handler(arguments: dict[str, Any]) -> str:
        recorded.append(dict(arguments))
        return "{}"

    runner = FlashRunner(
        ScriptedProvider([
            ModelCallResponse(content="完成", usage=Usage(prompt_tokens=1, completion_tokens=1))
        ]),
        tool_executor=MappingToolExecutor({"create_ticket": handler}),
    )
    request = RunRequest(
        messages=[{"role": "user", "content": "建个工单"}],
        mode=ExecutionMode.FAST_TOOL,
        tool_specs=[],
        max_model_calls=2,
        max_tool_rounds=1,
        approved_tool_calls=[
            {"id": "c1", "call_id": "c2", "name": "create_ticket", "arguments": {"title": TITLE}}
        ],
    )
    result = await runner.run(request)
    assert recorded == []
    assert len(result.tool_results) == 1
    assert result.tool_results[0].is_error is True
    assert result.tool_results[0].error_code == "APPROVED_CALL_INVALID"
