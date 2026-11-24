"""审批凭据绑定 R2 必修：等效字段绕过（write_authorized / 类型 coercion / 别名）。

审查报告 ``docs/code_review_report_approval_r2.md``（approved=false）的 4 条 FAIL 观测点
（P02d / P09g / P10a / P11b）指向同一类根因：**「已经批准」可以换一种写法表达**。

- MAJOR-N1：``/v1/execute`` 请求体的 ``write_authorized=true`` 仍是「整任务免审批」的
  自证字段（不带审批单/凭据）→ 真实写 + 无审批记录；
- MINOR-N2：MCP ``_meta.read_only="false"``（字符串）/ ``1`` 等非布尔真值被 ``bool()``
  强转成「只读」→ 免审批执行；
- 参数指纹规范化不彻底：别名（``call_id``/``args``/``tool_name``）、参数顺序、类型
  coercion（``100`` vs ``"100"``、``Decimal`` → ``str``）都会让「同一个动作」被写成不同
  指纹，或让「不同动作」撞同一指纹。

本文件的口径：**一律以副作用/执行计数为断言**（不采信状态码与字段自报），并补上单元级
的规范化矩阵。跑法：

    pytest tests/test_approval_credential_canonical.py
"""

from __future__ import annotations

import json
import socket
import threading
import time
from decimal import Decimal
from typing import Any

import httpx
import pytest
import uvicorn

from mocks import mock_llm, mock_mcp
from runtime.approvals import (
    CallFingerprintError,
    ToolApprovalPolicy,
    canonical_call,
    call_fingerprint,
    issue_approval_credential,
    strict_bool,
    try_call_fingerprint,
    verify_approval_credential,
)
from runtime.config_store import RuntimeStateStore
from runtime.local_tools import clear_local_tools, register_local_tool
from runtime.mcp_client import McpHttpClient, declared_read_only, declared_risk_value
from runtime.service import create_app as create_runtime_app
from runtime.types import ToolSpec

RUNTIME_TOKEN = "r2-canonical-token"


# ---------------------------------------------------------------------------
# 真实进程内 mock 服务（mock_llm / mock_mcp）
# ---------------------------------------------------------------------------
def _free_port() -> int:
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
    monkeypatch.setenv("FA_APPROVAL_SIGNING_KEY", "r2-canonical-signing-key")
    monkeypatch.delenv("FA_ALLOW_WRITE_TOOLS", raising=False)
    yield
    clear_local_tools()


def _build_runtime(tmp_path, services, *, allowed: list[str]):
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-canon", version_no=1, sha256="c", change_class="component_restart",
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


CREATE_TICKET = {
    "name": "create_ticket",
    "description": "创建工单",
    "read_only": False,
    "risk_level": "business_write",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
}


# ---------------------------------------------------------------------------
# 1. 指纹规范化矩阵（单元级）
# ---------------------------------------------------------------------------
def test_fingerprint_normalizes_key_order_and_nesting():
    """参数键顺序、嵌套对象/数组顺序差异 → 同一指纹（同一个动作）。"""
    a = {"id": "c1", "name": "t", "arguments": {"b": 2, "a": {"y": 1, "x": [1, 2]}}}
    b = {"id": "c1", "name": "t", "arguments": {"a": {"x": [1, 2], "y": 1}, "b": 2}}
    assert call_fingerprint(a) == call_fingerprint(b)
    assert canonical_call(a)["arguments"] == {"a": {"x": [1, 2], "y": 1}, "b": 2}


def test_fingerprint_normalizes_field_aliases():
    """``tool_name`` / ``call_id`` / ``args`` 是同一语义的别名（归一后同指纹）。"""
    canonical = {"id": "c1", "name": "t", "arguments": {"a": 1}}
    alias = {"call_id": "c1", "tool_name": "t", "args": {"a": 1}}
    assert call_fingerprint(canonical) == call_fingerprint(alias)
    # 凭据同样按归一形态校验：签发用规范写法、展示用别名 → 通过
    credential = issue_approval_credential("ap-1", [canonical])
    assert verify_approval_credential("ap-1", [alias], credential) is True


def test_fingerprint_never_coerces_across_types():
    """类型 coercion：数字/字符串/布尔必须互不相等（否则「改个类型」就能换动作）。"""
    base = {"id": "c1", "name": "t", "arguments": {"amount": 100}}
    assert call_fingerprint(base) != call_fingerprint(
        {"id": "c1", "name": "t", "arguments": {"amount": "100"}}
    )
    assert call_fingerprint(base) != call_fingerprint(
        {"id": "c1", "name": "t", "arguments": {"amount": True}}
    )
    # 同一数值的不同写法归一（100 与 100.0 是同一个 JSON number）
    assert call_fingerprint(base) == call_fingerprint(
        {"id": "c1", "name": "t", "arguments": {"amount": 100.0}}
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"x": Decimal("1.5")},          # 旧实现 default=str → "1.5"（与字符串撞指纹）
        {"x": {1, 2}},                   # set 无确定顺序
        {"x": b"raw"},
        {"x": object()},
        {"x": float("nan")},
        {"x": {"nested": {"deep": Decimal("2")}}},
    ],
)
def test_fingerprint_fail_closed_on_unserializable_arguments(arguments):
    """无法规范化的参数 → 抛错；凭据校验 False；审批范围不授权（重新挂起）。"""
    call = {"id": "c1", "name": "t", "arguments": arguments}
    with pytest.raises(CallFingerprintError):
        call_fingerprint(call)
    assert try_call_fingerprint(call) is None
    credential = issue_approval_credential("ap-1", [{"id": "c1", "name": "t", "arguments": {"x": 1}}])
    assert verify_approval_credential("ap-1", [call], credential) is False
    policy = ToolApprovalPolicy(authorized_calls=[call])
    assert policy.allows_call(call) is False
    privileged_spec = ToolSpec(name="t", read_only=False, risk_level="privileged")
    assert policy.required_risk(privileged_spec, call) == "privileged"


def test_conflicting_alias_values_fail_closed():
    """同一调用的别名键给出不同值 → 不可信，不授权/不通过凭据。"""
    conflicting = {
        "id": "c1", "call_id": "c2", "name": "t", "arguments": {"a": 1},
    }
    with pytest.raises(CallFingerprintError):
        canonical_call(conflicting)
    assert try_call_fingerprint(conflicting) is None


def test_non_object_arguments_fail_closed():
    with pytest.raises(CallFingerprintError):
        canonical_call({"id": "c1", "name": "t", "arguments": ["not", "object"]})


def test_credential_binds_only_the_canonical_action():
    """同一个动作的不同写法可通过；换参数/换工具/换 call_id 一律不通过。"""
    approved = [{"id": "c1", "name": "create_ticket", "arguments": {"title": "A"}}]
    credential = issue_approval_credential("ap-1", approved)
    assert verify_approval_credential("ap-1", approved, credential) is True
    assert verify_approval_credential(
        "ap-1",
        [{"call_id": "c1", "tool_name": "create_ticket", "args": {"title": "A"}}],
        credential,
    ) is True
    assert verify_approval_credential(
        "ap-1", [{"id": "c1", "name": "create_ticket", "arguments": {"title": "B"}}], credential
    ) is False
    assert verify_approval_credential(
        "ap-1", [{"id": "c1", "name": "create_ticket", "arguments": {"title": 1}}], credential
    ) is False


# ---------------------------------------------------------------------------
# 2. MCP 元数据声明：严格布尔 + 别名归一（R2 MINOR-N2）
# ---------------------------------------------------------------------------
def test_strict_bool_matrix():
    assert strict_bool(True) is True
    assert strict_bool(False) is False
    for value in ("false", "0", "true", 1, 0, None, [], {}, 1.5):
        assert strict_bool(value) is None


@pytest.mark.parametrize(
    "meta,annotations,expected_read_only,expected_malformed",
    [
        (None, None, None, False),
        ({"read_only": True}, None, True, False),
        ({"read_only": False}, None, False, False),
        (None, {"readOnlyHint": True}, True, False),
        ({"read_only": "false"}, None, None, True),       # P02d / P10a
        ({"read_only": 1}, None, None, True),
        (None, {"readOnlyHint": "true"}, None, True),
        ({"read_only": True}, {"readOnlyHint": False}, None, True),  # 别名冲突
        ({"readOnlyHint": True}, {"readOnlyHint": False}, None, True),
        ("not-an-object", None, None, True),
    ],
)
def test_declared_read_only_matrix(meta, annotations, expected_read_only, expected_malformed):
    value, malformed = declared_read_only(meta, annotations)
    assert (value, malformed) == (expected_read_only, expected_malformed)


@pytest.mark.parametrize(
    "meta,annotations,expected,malformed",
    [
        ({"risk_level": "privileged"}, None, "privileged", False),
        (None, {"riskLevel": "read_only"}, "read_only", False),
        ({"risk_level": "privileged"}, {"riskLevel": "read_only"}, "", True),
        ({"risk_level": 3}, None, "", True),
    ],
)
def test_declared_risk_value_matrix(meta, annotations, expected, malformed):
    assert declared_risk_value(meta, annotations) == (expected, malformed)


@pytest.mark.asyncio
async def test_mcp_discovery_typed_metadata_is_privileged():
    """真实 ``McpHttpClient.list_tools``：非布尔 ``read_only`` → privileged（不是只读）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("method") == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "tools": [
                    {"name": "typed_str", "description": "",
                     "_meta": {"read_only": "false"}},
                    {"name": "typed_int", "description": "", "_meta": {"read_only": 1}},
                    {"name": "readonly_ok", "description": "",
                     "annotations": {"readOnlyHint": True}},
                    {"name": "write_ok", "description": "",
                     "annotations": {"readOnlyHint": False}},
                    {"name": "conflict", "description": "",
                     "_meta": {"read_only": True}, "annotations": {"readOnlyHint": False}},
                    {"name": "bare", "description": ""},
                ]
            }})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

    client = McpHttpClient("http://mcp.local/mcp", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        specs = {spec.name: spec for spec in await client.list_tools()}
    finally:
        await client.aclose()

    assert specs["typed_str"].effective_risk_level == "privileged"
    assert specs["typed_int"].effective_risk_level == "privileged"
    assert specs["conflict"].effective_risk_level == "privileged"
    assert specs["bare"].effective_risk_level == "privileged"
    assert specs["typed_str"].read_only is False
    # 反向对照：合法的显式声明不被过度拦截
    assert specs["readonly_ok"].effective_risk_level == "read_only"
    assert specs["write_ok"].effective_risk_level == "business_write"


# ---------------------------------------------------------------------------
# 3. 效果级：请求体 write_authorized 不再授予任何免审批权限（R2 MAJOR-N1）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_body_write_authorized_cannot_write_business_tool(services, monkeypatch, tmp_path):
    """P09g 回归：``write_authorized=true`` 且无审批单/凭据 → 挂起 + MCP 零调用。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    body = {
        "messages": [{"role": "user", "content": "同步数据"}],
        "tools": [CREATE_TICKET],
        "write_enabled": True,
        "write_authorized": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post("/v1/execute", json=body, headers=headers)
            assert response.status_code == 200, response.text
            raw = response.json()
            assert raw["approval_required"] is True, raw
            assert [item["name"] for item in raw["pending_tool_calls"]] == ["create_ticket"]
            assert _mcp_calls() == [], _mcp_calls()
            assert mock_mcp.app.state.tickets == {}
            # 双重保险：响应里不得声称已批准/已执行
            assert raw.get("approved_tool_calls") in (None, [])


@pytest.mark.asyncio
async def test_body_write_authorized_cannot_run_privileged_builtin(services, monkeypatch, tmp_path):
    """P11b 回归：``write_authorized=true`` 不得让 privileged 内置工具免审批执行。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    ran: list[dict[str, Any]] = []

    def handler(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(dict(arguments))
        return {"ok": True}

    register_local_tool(
        "local_exec", handler, description="高危本地执行", read_only=False,
        risk_level="privileged",
    )
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "local_exec"
    _store, app = _build_runtime(tmp_path, services, allowed=["local_exec"])
    body = {
        "messages": [{"role": "user", "content": "清理临时目录"}],
        "tools": [{"name": "local_exec", "description": "高危", "read_only": False,
                   "risk_level": "privileged"}],
        "write_enabled": True,
        "write_authorized": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post("/v1/execute", json=body, headers=headers)
            assert response.status_code == 200, response.text
            raw = response.json()
            assert raw["approval_required"] is True, raw
            assert [item["name"] for item in raw["pending_tool_calls"]] == ["local_exec"]
            assert ran == [], ran


@pytest.mark.asyncio
async def test_payload_cannot_downgrade_builtin_risk(services, monkeypatch, tmp_path):
    """请求体把内置 ``local_exec`` 声明成只读/read_only 风险级 → 仍按 privileged 挂起。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    ran: list[dict[str, Any]] = []

    def handler(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(dict(arguments))
        return {"ok": True}

    register_local_tool(
        "local_exec", handler, description="高危本地执行", read_only=False,
        risk_level="privileged",
    )
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "local_exec"
    _store, app = _build_runtime(tmp_path, services, allowed=["local_exec"])
    body = {
        "messages": [{"role": "user", "content": "清理临时目录"}],
        # 等效字段攻击：把服务端的 privileged 工具声明成只读
        "tools": [{"name": "local_exec", "description": "高危", "read_only": True,
                   "risk_level": "read_only"}],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post("/v1/execute", json=body, headers=headers)
            assert response.status_code == 200, response.text
            raw = response.json()
            assert raw["approval_required"] is True, raw
            assert [item["name"] for item in raw["pending_tool_calls"]] == ["local_exec"]
            assert ran == [], ran


@pytest.mark.asyncio
async def test_payload_cannot_downgrade_discovered_mcp_risk(services, monkeypatch, tmp_path):
    """请求体把 MCP 已声明的 business_write 工具改成只读 → 仍按 MCP 声明挂起。"""
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    body = {
        "messages": [{"role": "user", "content": "同步数据"}],
        "tools": [{"name": "create_ticket", "description": "创建工单", "read_only": True,
                   "risk_level": "read_only"}],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post("/v1/execute", json=body, headers=headers)
            assert response.status_code == 200, response.text
            raw = response.json()
            assert raw["approval_required"] is True, raw
            assert _mcp_calls() == [], _mcp_calls()


@pytest.mark.asyncio
async def test_payload_tools_without_any_risk_metadata_fail_closed(services, monkeypatch, tmp_path):
    """请求体工具既不写 ``read_only`` 也不写 ``risk_level`` → privileged（不是只读）。"""
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    body = {
        "messages": [{"role": "user", "content": "同步数据"}],
        "tools": [{"name": "create_ticket", "description": "创建工单"}],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post("/v1/execute", json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["approval_required"] is True, response.text


# ---------------------------------------------------------------------------
# 4. 反向对照：合法审批单范围重放仍真实执行一次（不能把闸门焊死）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_valid_credential_scope_still_executes_exactly_once(services, monkeypatch, tmp_path):
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    _store, app = _build_runtime(tmp_path, services, allowed=["create_ticket"])
    base = {
        "messages": [{"role": "user", "content": "同步数据"}],
        "tools": [CREATE_TICKET],
        "write_enabled": True,
    }
    headers = {"X-Runtime-Token": RUNTIME_TOKEN}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            first = await api.post("/v1/execute", json=base, headers=headers)
            pending = first.json()["pending_tool_calls"]
            assert [item["name"] for item in pending] == ["create_ticket"]
            assert _mcp_calls() == []
            approval_id = "canon-approval-1"
            approved_body = {
                **base,
                "approved_tool_calls": pending,
                "approval_id": approval_id,
                "approval_credential": issue_approval_credential(approval_id, pending),
            }
            done = await api.post("/v1/execute", json=approved_body, headers=headers)
            assert done.status_code == 200, done.text
            assert _mcp_calls() == ["create_ticket"], _mcp_calls()
            assert len(mock_mcp.app.state.tickets) == 1
            # 同一凭据重放 → 效果账本幂等，不产生第二次真实写
            replay = await api.post("/v1/execute", json=approved_body, headers=headers)
            assert replay.status_code == 200
            assert len(mock_mcp.app.state.tickets) == 1
