"""v1.3.1 HTTP-CHANNEL-CATALOG：通道工具目录纳入独立 HTTP 工具（修下发缺口）。

缺陷（W4-R3）：执行工具集含独立 ``http_request``/``http_request_write``（
``runtime/service.py::_local_tools`` → ``build_http_tools``），但通道工具目录
（``runtime/channel_tools.py::build_channel_tool_payloads``）只从 ``_REGISTRY`` 与
调用方 ``extra_specs`` 拼装 —— HTTP 工具是**动态构建**、从未进 ``_REGISTRY``，
于是「配了但看不见」：企微通道下发给 LLM 的 Schema 里没有 ``http_request``。

本文件的断言口径（全部是效果级/字典级，不看接口 200）：

| 门禁 | 用例 |
|---|---|
| 目录自带同源构造（不依赖调用方 extra_specs） | ``test_module_catalog_*`` |
| LLM 真实收到的 Schema 含 ``http_request`` | ``test_channel_llm_schema_*`` |
| ``enabled=false`` 两面都不含 | ``test_module_*_when_disabled`` / ``test_channel_llm_schema_excludes_*`` |
| 写工具闸门（``allow_write`` × 写面可达 × ``FA_ALLOW_WRITE_TOOLS``） | ``test_write_tool_gate_*`` |
| 通道侧调用经审批（privileged 挂起、不出网） | ``test_channel_http_write_requires_approval`` |
| 通道侧调用经审计（``tool_audit`` 事件落盘，与执行集同一 sink） | ``test_channel_http_request_call_is_audited`` |
| 多 app/每通道按自身生效配置构建、per-run 重建 | ``test_per_app_config_isolation`` |
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from mocks import mock_llm
from runtime.channel_tools import build_channel_tool_payloads, http_tool_specs
from runtime.channels.runner_result import ChannelRunContext
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app

SESSION_KEY = "wecom-main|zhangsan|chat-1"


# --------------------------------------------------------------------------- 测试替身
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _InProcessServer:
    """进程内 uvicorn（mock-llm 的 OpenAI 兼容端点）。"""

    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off"
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> "_InProcessServer":
        self._thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if getattr(self._server, "started", False):
                return self
            time.sleep(0.02)
        raise RuntimeError("mock-llm 未能在 15s 内启动")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


@pytest.fixture(scope="module")
def llm() -> Any:
    server = _InProcessServer(mock_llm.app).start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(autouse=True)
def _clean_state() -> Any:
    """mock-llm 的 state 是**模块级全局**：本文件的用例必须互不污染，且拆卸时复位。"""
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None
    saved_env = {
        name: os.environ.pop(name, None)
        for name in ("FA_MCP_URL", "FA_MOCK_MCP_URL", "FA_ALLOW_WRITE_TOOLS")
    }
    try:
        yield
    finally:
        mock_llm.app.state.scenario_override = None
        mock_llm.app.state.tool_override = None
        mock_llm.app.state.tool_arguments = None
        for name, value in saved_env.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


# --------------------------------------------------------------------------- 装配
def _config(
    llm_url: str,
    *,
    http_section: dict[str, Any] | None = None,
    allowed: list[str] | None = None,
    write_approval_required: bool = True,
) -> dict[str, Any]:
    tools: dict[str, Any] = {}
    if allowed is not None:
        tools["allowed"] = allowed
    if http_section is not None:
        tools["http_request"] = http_section
    return {
        "schema_version": "1.0",
        "runner": {
            "engine": "flash",
            "mode": "fast_tool",
            "max_model_calls": 2,
            "max_tool_rounds": 1,
            "max_recovery_calls": 0,
            "max_visible_tools": 16,
        },
        "provider": {"base_url": f"{llm_url}/v1", "model": "mock-small"},
        "tools": tools,
        "channels": [
            {
                "name": "wecom-main",
                "channel_type": "wecom",
                "enabled": True,
                "settings": {
                    "bot_id": "bot-1",
                    "allowed_users": ["zhangsan"],
                    "require_mention": False,
                    "max_segment_chars": 800,
                    "write_approval_required": write_approval_required,
                    "heartbeat_seconds": 1.0,
                    "reconnect_max_seconds": 1.0,
                    "long_connection_url": "ws://127.0.0.1:9",
                    "secret_env": "",
                },
            }
        ],
    }


def _build_app(tmp_path: Path, llm_url: str, **kwargs: Any):  # noqa: ANN202
    root = tmp_path / "rt"
    store = RuntimeStateStore(root)
    store.apply_config(
        version_id="v-http-catalog",
        version_no=1,
        sha256="catalog",
        change_class="component_restart",
        body=_config(llm_url, **kwargs),
    )
    return create_app(store=store, state_dir=str(root), enable_channels=True), root


async def _run_channel(app, text: str = "帮我查一下接口", context: Any = None):  # noqa: ANN001, ANN202
    runner = app.state.channel_manager._approval_runner
    return await runner(SESSION_KEY, text, context or ChannelRunContext())


def _llm_tools() -> dict[str, dict[str, Any]]:
    """mock-llm 真实收到的工具 Schema（按工具名索引）。"""
    request = mock_llm.app.state.requests[0]["body"]
    return {tool["function"]["name"]: tool["function"] for tool in request.get("tools") or []}


def _audit_events(root: Path) -> list[dict[str, Any]]:
    directory = root / "audit"
    if not directory.is_dir():
        return []
    events: list[dict[str, Any]] = []
    for path in sorted(directory.glob("tool_calls-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    return events


def _call_tool(name: str, arguments: dict[str, Any]) -> None:
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = name
    mock_llm.app.state.tool_arguments = arguments


def _names(payloads: list[dict[str, Any]]) -> set[str]:
    return {item["name"] for item in payloads}


# --------------------------------------------------------------------------- 1. 目录自带同源构造
async def test_module_catalog_includes_http_request_when_enabled() -> None:
    """``build_channel_tool_payloads`` 不依赖任何 ``extra_specs`` 也要带 ``http_request``。"""
    payloads = await build_channel_tool_payloads({"tools": {"http_request": {"enabled": True}}})
    names = _names(payloads)
    assert "http_request" in names, payloads
    entry = next(item for item in payloads if item["name"] == "http_request")
    assert entry["read_only"] is True
    assert entry["risk_level"] == "read_only"
    # 写工具默认不下发（allow_write 未开）
    assert "http_request_write" not in names, payloads
    # Schema 是真实参数 Schema，不是空壳
    assert entry["parameters"]["required"] == ["url"]


async def test_module_catalog_excludes_http_request_when_disabled() -> None:
    """``enabled=false`` / 无该配置段 → 目录与执行集一样不包含 HTTP 工具。"""
    assert await build_channel_tool_payloads({"tools": {"http_request": {"enabled": False}}}) == []
    assert await build_channel_tool_payloads({"tools": {}}) == []
    assert await build_channel_tool_payloads({}) == []


async def test_module_catalog_write_tool_follows_allow_write() -> None:
    """写工具要 ``tools.http_request.allow_write`` 严格 True 才下发，且标 privileged。"""
    config = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}
    without_write = await build_channel_tool_payloads(
        config, write_tools_enabled=False
    )
    assert "http_request_write" not in _names(without_write), without_write

    with_write = await build_channel_tool_payloads(config, write_tools_enabled=True)
    assert "http_request_write" in _names(with_write), with_write
    entry = next(item for item in with_write if item["name"] == "http_request_write")
    assert entry["read_only"] is False
    assert entry["risk_level"] == "privileged", "写工具必须落 privileged，审批闸门才咬得住"
    assert "body" in entry["parameters"]["properties"]


async def test_write_tool_gate_default_is_fail_closed() -> None:
    """MINOR-1：省略 ``write_tools_enabled`` 时默认 **不下发写工具**（fail-closed）。

    旧默认 ``True`` 与 ``/v1/execute`` 的 ``payload.write_enabled: bool = False`` 反向，
    未来新调用方省略该参数、且管理员已开 ``allow_write=true`` 时，会让目录下发写工具、
    执行端剔除。现在默认与执行端同向：不显式声明写面可达 = 写面不可达。
    """
    config = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}

    catalog = await build_channel_tool_payloads(config)  # 不传 write_tools_enabled
    assert "http_request_write" not in _names(catalog), catalog
    assert "http_request" in _names(catalog), "读工具不受默认值影响"

    specs = http_tool_specs(config)  # 不传 write_tools_enabled
    assert {spec.name for spec in specs} == {"http_request"}

    # 显式 True 才放行（与执行端 write_enabled=True 对齐）
    assert "http_request_write" in _names(
        await build_channel_tool_payloads(config, write_tools_enabled=True)
    )


async def test_write_tool_gate_matches_execution_set() -> None:
    """写面不可达（通道关闭审批 + 无 ``FA_ALLOW_WRITE_TOOLS``）→ 写工具**不下发**。

    与 ``/v1/execute`` 的 ``write_enabled``（``write_tools_allowed() or 调用方声明``）
    同一判定：执行端会把它从 Schema 剔除，目录就不该先让模型看见。
    """
    config = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}

    gate_open = await build_channel_tool_payloads(config, write_tools_enabled=True)
    assert "http_request_write" in _names(gate_open), gate_open

    gate_shut = await build_channel_tool_payloads(config, write_tools_enabled=False)
    names = _names(gate_shut)
    assert "http_request_write" not in names, gate_shut
    assert "http_request" in names, "读工具不受写面闸门影响"


async def test_env_write_switch_cannot_bypass_allow_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """``FA_ALLOW_WRITE_TOOLS=1`` 不能替配置里的 ``allow_write=false`` 开路（三重闸门）。"""
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "1")
    config = {"tools": {"http_request": {"enabled": True}}}  # allow_write 缺省 false
    payloads = await build_channel_tool_payloads(config, write_tools_enabled=True)
    assert "http_request_write" not in _names(payloads), payloads

    specs = http_tool_specs(config, write_tools_enabled=True)
    assert {spec.name for spec in specs} == {"http_request"}


async def test_http_tools_respect_allowed_and_denied() -> None:
    """``tools.allowed``/``tools.denied`` 对 HTTP 工具同样生效（未授权不进 Schema）。"""
    config = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}
    only_local = await build_channel_tool_payloads(
        {**config, "tools": {
            **config["tools"], "allowed": ["local_exec"]}},
        write_tools_enabled=True,
    )
    assert _names(only_local) == set(), only_local

    denied_read = await build_channel_tool_payloads(
        {**config, "tools": {
            **config["tools"], "denied": ["http_request"]}},
        write_tools_enabled=True,
    )
    assert _names(denied_read) == {"http_request_write"}, denied_read


# --------------------------------------------------------------------------- 2. 端到端：LLM 真实收到的 Schema
async def test_channel_llm_schema_includes_http_request(llm, tmp_path) -> None:
    app, _root = _build_app(tmp_path, llm.url, http_section={"enabled": True})
    await _run_channel(app)
    tools = _llm_tools()
    assert "http_request" in tools, f"通道下发的 Schema 必须含 http_request：{sorted(tools)}"
    assert tools["http_request"]["parameters"]["required"] == ["url"]
    assert "http_request_write" not in tools, sorted(tools)


async def test_channel_llm_schema_excludes_http_request_when_disabled(llm, tmp_path) -> None:
    app, _root = _build_app(tmp_path, llm.url, http_section={"enabled": False})
    await _run_channel(app)
    tools = _llm_tools()
    assert "http_request" not in tools, sorted(tools)
    assert "local_exec" in tools, "其余内置工具不受影响"


async def test_channel_write_tool_follows_channel_write_face(llm, tmp_path) -> None:
    """通道关闭写审批（且无环境开关）时，LLM 也不该看见 http 写工具（口径与执行集一致）。

    ``write_approval_required`` 由**通道配置**决定、随每条消息以 ``ChannelRunContext``
    传给 runner —— 这里按通道真实行为传 False（关审批），模拟「通道写面不可达」。
    """
    app_off, _root = _build_app(
        tmp_path / "off",
        llm.url,
        http_section={"enabled": True, "allow_write": True},
        write_approval_required=False,
    )
    await _run_channel(app_off, context=ChannelRunContext(write_approval_required=False))
    tools_off = _llm_tools()
    assert "http_request" in tools_off, sorted(tools_off)
    assert "http_request_write" not in tools_off, sorted(tools_off)

    mock_llm.app.state.requests = []
    app_on, _root_on = _build_app(
        tmp_path / "on",
        llm.url,
        http_section={"enabled": True, "allow_write": True},
        write_approval_required=True,
    )
    await _run_channel(app_on, context=ChannelRunContext(write_approval_required=True))
    tools_on = _llm_tools()
    assert "http_request_write" in tools_on, sorted(tools_on)


# --------------------------------------------------------------------------- 3. 审批 + 审计同源
async def test_channel_http_request_call_is_audited(llm, tmp_path) -> None:
    """通道侧（企微路径）真实调用 ``http_request`` → 走执行集同一审计 sink 落盘。

    目标用环回地址：SSRF guard 必须拒绝（不出网），审计事件仍是 ``tool=http_request``
    且带 session/call 上下文 —— 证明通道路径真的执行到了这个工具、并且记了账。
    """
    app, root = _build_app(tmp_path, llm.url, http_section={"enabled": True})
    _call_tool("http_request", {"method": "GET", "url": "http://127.0.0.1:9/secret?token=leak"})
    result = await _run_channel(app)
    assert result.succeeded is True, (result.error, result.user_message)

    events = [item for item in _audit_events(root) if item.get("tool") == "http_request"]
    assert len(events) == 1, events
    event = events[0]
    assert event["session_key"] == SESSION_KEY
    assert event["risk_level"] == "read_only"
    assert event["outcome"] == "failure"
    assert str(event["error_code"]).startswith("HTTP_BLOCKED"), event
    assert event["blocked_reason"], event
    assert event["call_id"], event
    # 脱敏：查询串（可能带 token）不进审计
    assert "leak" not in json.dumps(event, ensure_ascii=False), event
    assert event["url"].startswith("http://127.0.0.1")


async def test_channel_http_write_requires_approval(llm, tmp_path) -> None:
    """通道侧 ``http_request_write``（privileged）→ 每次调用挂起审批、未获批不执行。"""
    app, root = _build_app(
        tmp_path,
        llm.url,
        http_section={"enabled": True, "allow_write": True},
        write_approval_required=True,
    )
    _call_tool("http_request_write", {
        "method": "POST", "url": "http://127.0.0.1:9/write", "body": "{\"a\":1}",
    })
    result = await _run_channel(app)
    assert result.approval_required is True, (result.succeeded, result.user_message)
    assert result.approval_reason == "risk_level", result.approval_reason
    assert [item["name"] for item in result.pending_tool_calls] == ["http_request_write"], (
        result.pending_tool_calls
    )
    # 未批准 → 没有任何工具执行，也就没有审计事件
    assert _audit_events(root) == [], _audit_events(root)


# --------------------------------------------------------------------------- 4. 每 app 按自身生效配置构建
async def test_per_app_config_isolation(llm, tmp_path) -> None:
    """两个 app（各自生效配置）互不影响；同一 app 每次 run 都重新构建目录。"""
    enabled, _root_a = _build_app(tmp_path / "a", llm.url, http_section={"enabled": True})
    await _run_channel(enabled)
    assert "http_request" in _llm_tools()

    mock_llm.app.state.requests = []
    disabled, _root_b = _build_app(tmp_path / "b", llm.url, http_section={"enabled": False})
    await _run_channel(disabled)
    assert "http_request" not in _llm_tools()

    # 同一 app 第二次 run：目录仍按同一份生效配置重建（预算随工具实例每 run 重置的语义不变）
    mock_llm.app.state.requests = []
    await _run_channel(enabled)
    assert "http_request" in _llm_tools()


async def test_caller_http_specs_cannot_bypass_gate() -> None:
    """调用方自带一份**未过开关**的 HTTP spec 不能把写工具塞回目录（闸门不可绕过）。"""
    from runtime.http_tool import build_http_tools

    unfiltered = [tool.to_spec() for tool in build_http_tools(config_provider=lambda: {})]
    config = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}
    payloads = await build_channel_tool_payloads(
        config, extra_specs=unfiltered, write_tools_enabled=False
    )
    assert _names(payloads) == {"http_request"}, payloads


def test_module_level_no_registry_dependency() -> None:
    """目录构造不读全局注册表：``http_tool_specs`` 纯粹由配置决定（同源、无副作用）。"""
    enabled = {"tools": {"http_request": {"enabled": True, "allow_write": True}}}
    first = http_tool_specs(enabled, write_tools_enabled=True)
    second = http_tool_specs(enabled, write_tools_enabled=True)
    assert [spec.name for spec in first] == ["http_request", "http_request_write"]
    # 每次调用都是**新建**工具实例（HttpCallBudget 随实例创建 → 每 run 重置）
    assert first[0] is not second[0]
    assert all(spec.server == "builtin" for spec in first)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")
