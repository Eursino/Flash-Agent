"""t_ad5ccbad（v1.3.5）：``local_exec`` 免审批开关 ``auto_approve``。

覆盖口径（每条都以真实执行/真实审计为断言，不看「接口 200」）：

| 需求 | 用例 |
|---|---|
| 配置对象化 {enabled, auto_approve}，兼容旧 boolean | ``test_config_schema_*`` |
| 免审批只作用于 local_exec | ``test_auto_approve_policy_scope`` + ``test_other_privileged_tool_stays_gated`` |
| 缺省 / false → 仍审批挂起（不执行） | ``test_default_and_false_still_require_approval`` |
| true → 直接执行 + 审计 auto_approved=true（脱敏） | ``test_auto_approve_runs_and_audits`` |
| 旧 boolean 写法 → 工具照常启用、仍审批 | ``test_legacy_boolean_form_behaviour`` |
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from mocks import mock_llm
from runtime.approvals import ToolApprovalPolicy
from runtime.config_store import RuntimeStateStore
from runtime.local_exec import local_exec_auto_approve, local_exec_enabled
from runtime.local_tools import clear_local_tools
from runtime.service import create_app as create_runtime_app
from shared.protocols.config_schema import (
    RUNTIME_CONFIG_SCHEMA,
    default_runtime_config,
    resolve_local_exec_settings,
)
from tests.test_audit_tool_chain_approval import InProcessServer

RUNTIME_TOKEN = "t-ad5ccbad-token"
SCHEMA_VALIDATOR = Draft202012Validator(RUNTIME_CONFIG_SCHEMA)

#: 命令里刻意夹一段凭据：审计必须脱敏（明文只允许出现在工作区文件里）。
SECRET = "supersecret-credential-123"
COMMAND = f"echo 'API_KEY={SECRET}' > marker.txt && echo TOKEN_OK"


# ---------------------------------------------------------------------------
# 1. 配置 Schema：对象化 + 旧 boolean 兼容
# ---------------------------------------------------------------------------
def _schema_errors(tools_extra: dict[str, Any]) -> list[str]:
    body = default_runtime_config()
    body["tools"] = tools_extra
    return [error.message for error in SCHEMA_VALIDATOR.iter_errors(body)]


@pytest.mark.parametrize(
    ("tools_extra", "expect_enabled", "expect_auto"),
    [
        ({"local_exec": True}, True, False),
        ({"local_exec": False}, False, False),
        ({"local_exec": {"enabled": True, "auto_approve": False}}, True, False),
        ({"local_exec": {"enabled": True, "auto_approve": True}}, True, True),
        ({"local_exec": {"auto_approve": True}}, True, True),
        ({"local_exec": {"enabled": False, "auto_approve": True}}, False, False),
        ({"local_exec": {}}, True, False),
    ],
)
def test_config_schema_accepts_legacy_and_object_forms(
    tools_extra: dict[str, Any], expect_enabled: bool, expect_auto: bool
) -> None:
    assert _schema_errors(tools_extra) == [], tools_extra
    conf = {"tools": tools_extra}
    settings = resolve_local_exec_settings(conf)
    assert local_exec_enabled(conf) is expect_enabled
    assert local_exec_auto_approve(conf) is expect_auto
    assert settings.enabled is expect_enabled and settings.auto_approve is expect_auto


def test_config_schema_rejects_non_boolean_switches() -> None:
    """``"true"``/``1`` 不是合法开关：Schema 拒绝，运行时也按未声明 fail-closed。"""
    assert _schema_errors({"local_exec": {"auto_approve": "true"}})
    assert _schema_errors({"local_exec": {"enabled": "yes"}})
    # 运行时：脏 enabled 不构成免审批；脏 auto_approve 不打开开关
    assert local_exec_auto_approve({"tools": {"local_exec": {"enabled": "yes", "auto_approve": True}}}) is False
    assert local_exec_auto_approve({"tools": {"local_exec": {"auto_approve": "true"}}}) is False


def test_console_delivery_warning_understands_object_form() -> None:
    """对象写法 ``{enabled: false}`` 必须与旧 boolean 一样触发「工具不下发」告警。"""
    from console.services.config_service import tool_delivery_warnings

    warnings = tool_delivery_warnings(
        {"runner": {"mode": "fast_tool"}, "tools": {"local_exec": {"enabled": False}}}
    )
    assert any(item["code"] == "TOOL_NOT_DELIVERED" for item in warnings), warnings
    # 开启时不应误报
    warnings_on = tool_delivery_warnings(
        {"runner": {"mode": "fast_tool"}, "tools": {"local_exec": {"enabled": True, "auto_approve": True}}}
    )
    assert not [item for item in warnings_on if item["code"] == "TOOL_NOT_DELIVERED"]


# ---------------------------------------------------------------------------
# 2. 审批策略层：只放行 local_exec
# ---------------------------------------------------------------------------
def test_auto_approve_policy_scope() -> None:
    policy = ToolApprovalPolicy(auto_approve_tools={"local_exec"})
    local = {"name": "local_exec", "call_id": "c1", "arguments": {"command": "echo hi"}}
    write = {
        "name": "http_request_write",
        "call_id": "c2",
        "arguments": {"url": "https://example.com/x", "method": "POST"},
    }
    assert policy.required_risk(None, local, risk_level="privileged") is None
    # 其它 privileged 工具不在集合内 → 仍挂起
    assert policy.required_risk(None, write, risk_level="privileged") == "privileged"
    # 默认策略（未配置开关）→ local_exec 仍挂起
    assert ToolApprovalPolicy().required_risk(None, local, risk_level="privileged") == "privileged"
    assert policy.describe()["auto_approve_tools"] == ["local_exec"]


# ---------------------------------------------------------------------------
# 3. 端到端：/v1/execute + mock LLM + 真实 local_exec 执行
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def llm_service():
    server = InProcessServer(mock_llm.app).start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch):
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None
    clear_local_tools()
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", RUNTIME_TOKEN)
    monkeypatch.delenv("FA_RUNTIME_WORKSPACE", raising=False)
    monkeypatch.delenv("FA_ALLOW_WRITE_TOOLS", raising=False)
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    yield
    clear_local_tools()


def _build_runtime(
    tmp_path, llm_service, *, local_exec: Any, extra_tools: dict[str, Any] | None = None,
    allowed: list[str] | None = None,
):
    tools: dict[str, Any] = {
        "allowed": allowed if allowed is not None else ["local_exec"],
        "denied": [],
        "local_exec": local_exec,
    }
    tools.update(extra_tools or {})
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-auto", version_no=1, sha256="auto", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2},
            "provider": {"base_url": f"{llm_service.url}/v1", "model": "mock-small"},
            "tools": tools,
        },
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"), enable_channels=False)
    return store, app


def _ask_llm_tool(name: str, arguments: dict[str, Any]) -> None:
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = name
    mock_llm.app.state.tool_arguments = arguments


async def _post_execute(app, body: dict[str, Any]) -> dict[str, Any]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            response = await api.post(
                "/v1/execute", json=body, headers={"X-Runtime-Token": RUNTIME_TOKEN}
            )
    assert response.status_code == 200, response.text
    return response.json()


def _audit_events(store: RuntimeStateStore) -> list[dict[str, Any]]:
    return [event for event in store.peek_tool_audits(limit=32) if event["tool"] == "local_exec"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "local_exec",
    [True, {"enabled": True, "auto_approve": False}],
    ids=["legacy-boolean-default", "object-auto-approve-false"],
)
async def test_default_and_false_still_require_approval(
    tmp_path, llm_service, local_exec: Any
) -> None:
    store, app = _build_runtime(tmp_path, llm_service, local_exec=local_exec)
    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "."})
    raw = await _post_execute(
        app, {"messages": [{"role": "user", "content": "跑一下技能脚本"}], "write_enabled": True}
    )
    assert raw["approval_required"] is True, raw
    assert [item["name"] for item in raw["pending_tool_calls"]] == ["local_exec"]
    assert raw["pending_tool_calls"][0]["risk_level"] == "privileged"
    assert not (tmp_path / "workspace" / "marker.txt").exists(), "审批前不得执行"
    assert _audit_events(store) == [], "未执行的调用不应有 local_exec 审计"


@pytest.mark.asyncio
async def test_auto_approve_runs_and_audits(tmp_path, llm_service) -> None:
    store, app = _build_runtime(
        tmp_path, llm_service, local_exec={"enabled": True, "auto_approve": True}
    )
    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "."})
    raw = await _post_execute(
        app, {"messages": [{"role": "user", "content": "跑一下技能脚本"}], "write_enabled": True}
    )
    # 免审批：不挂起、不产生 pending，命令真实执行
    assert raw["approval_required"] is False, raw
    assert raw["pending_tool_calls"] in ([], None), raw
    assert "local_exec" in raw["tools_used"], raw
    marker = tmp_path / "workspace" / "marker.txt"
    assert marker.is_file(), "auto_approve=true 必须直接执行命令"
    assert SECRET in marker.read_text(encoding="utf-8")

    events = _audit_events(store)
    assert len(events) == 1, events
    event = events[0]
    assert event["auto_approved"] is True
    assert event["risk_level"] == "privileged"
    assert event["outcome"] == "success"
    assert event["exit_code"] == 0
    assert event["workdir"] == "."
    assert "TOKEN_OK" in event["stdout_summary"]
    assert event["call_id"]
    dumped = json.dumps(event, ensure_ascii=False)
    assert SECRET not in dumped, f"审计不得含明文凭据: {dumped}"
    assert "API_KEY=***" in event["command"], event["command"]


@pytest.mark.asyncio
async def test_other_privileged_tool_stays_gated(tmp_path, llm_service, monkeypatch) -> None:
    """免审批开关只作用于 local_exec：http_request_write 仍每次挂起审批。"""
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    store, app = _build_runtime(
        tmp_path,
        llm_service,
        local_exec={"enabled": True, "auto_approve": True},
        extra_tools={"http_request": {"enabled": True, "allow_write": True}},
        allowed=["local_exec", "http_request_write"],
    )
    _ask_llm_tool(
        "http_request_write",
        {"url": "https://example.com/api", "method": "POST", "body": "{}"},
    )
    raw = await _post_execute(
        app, {"messages": [{"role": "user", "content": "同步数据"}], "write_enabled": True}
    )
    assert raw["approval_required"] is True, raw
    assert [item["name"] for item in raw["pending_tool_calls"]] == ["http_request_write"]
    assert raw["pending_tool_calls"][0]["risk_level"] == "privileged"


@pytest.mark.asyncio
async def test_legacy_boolean_form_behaviour(tmp_path, llm_service) -> None:
    """旧 boolean 写法：``true`` 工具照常启用（仍审批），``false`` 工具不下发。"""
    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "."})
    _store, app = _build_runtime(tmp_path / "on", llm_service, local_exec=True)
    raw = await _post_execute(
        app, {"messages": [{"role": "user", "content": "跑脚本"}], "write_enabled": True}
    )
    assert raw["approval_required"] is True, raw

    # false：模型仍被要求调 local_exec，但工具根本不进 Schema/执行集 → 不产生 pending 执行
    _ask_llm_tool("local_exec", {"command": COMMAND, "workdir": "."})
    store_off, app_off = _build_runtime(tmp_path / "off", llm_service, local_exec=False)
    raw_off = await _post_execute(
        app_off, {"messages": [{"role": "user", "content": "跑脚本"}], "write_enabled": True}
    )
    assert raw_off["approval_required"] is False, raw_off
    assert not (tmp_path / "off" / "workspace" / "marker.txt").exists()
    assert _audit_events(store_off) == []
