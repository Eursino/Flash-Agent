"""v1.3.5 FIX-TOOLS-ALLOWED-DEFAULT：默认 ``tools.allowed=[]`` 全禁陷阱。

**缺陷（诊断卡 t_a17488cd 的代码锚点）**：``default_runtime_config()`` 把
``tools.allowed`` 写成 ``[]``，而 M-02 的授权口径是**三态**：``None``（键缺失 / null）
= 不限制；``[]`` = 白名单空集 = **全部工具禁用**；``[names]`` = 仅这些工具。于是「只
启用 ``tools.http_request.enabled`` / 不动 ``allowed``」的新配置一出生就全禁：工具既不
进模型 Schema 也不许执行 → 模型只能把调用写成 DSML 文本 → 本轮判
``unresolved_tool_intent``（用户看到「工具没执行」而不是「配置错了」）。

本文件的断言口径（effect 级，不看接口 200）：

| 门禁 | 用例 |
|---|---|
| **before 证伪**：``allowed=[]`` + ``http_request.enabled=true`` → 工具 0 下发 → 模型写 DSML → unresolved | ``test_t6_*`` |
| **after**：默认配置（无 ``allowed``）+ ``enabled=true`` → Schema 含 ``http_request`` → 结构化 tool_call **真实执行**（审计留痕） | ``test_t7_*`` |
| 三态严格区分（``None`` / ``[]`` / ``[names]``，解析器 + Selector 两层） | ``test_t1_*`` / ``test_t3_*`` |
| 默认配置自身＝不限制，且仍是合法配置（``config_errors == []``） | ``test_t2_*`` |
| 目录级：默认配置下发工具；``[]`` 全禁（管理员显式意图保留）；``[names]`` 白名单 | ``test_t4_*`` |
| 存量配置兼容：已落库的 ``allowed=[]`` 合并后仍全禁，行为不变 | ``test_t5_*`` |
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from mocks import mock_llm
from runtime.channel_tools import build_channel_tool_payloads
from runtime.channels.runner_result import ChannelRunContext
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app
from runtime.tool_runtime import resolve_authorized_tools, resolve_denied_tools
from runtime.tool_selector import ToolSelector
from runtime.types import ToolSpec
from shared.protocols import config_merge
from shared.protocols.config_schema import (
    config_errors,
    default_runtime_config,
    schema_errors,
)

SESSION_KEY = "wecom-main|zhangsan|chat-1"

#: 诊断 §5.2 的真实原文（deepseek-flash 未收到 tools 时的形态）。
DSML_TEXT = (
    "<｜DSML｜calls>\n"
    '<｜DSML｜invoke name="http_request">\n'
    '<｜DSML｜parameter name="url" string="true">http://example.com/status</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜calls>"
)

_UNSET = object()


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
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    """mock-llm 的 state 是模块级全局：用例互不污染，拆卸时复位。"""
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
        mock_llm.app.state.requests = []
        for name, value in saved_env.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


# --------------------------------------------------------------------------- 装配
def _default_body(
    llm_url: str,
    *,
    http_enabled: bool = True,
    allowed: Any = _UNSET,
) -> dict[str, Any]:
    """**公司默认配置**（``default_runtime_config()``）+ 启用 HTTP 工具。

    ``allowed`` 只在显式传入时才写入 —— 与「新建模板 / 自动初始化公司默认」走的是
    同一个函数，因此这里的 body 就是真实默认配置的形态。
    """
    body = default_runtime_config()
    body["provider"]["base_url"] = f"{llm_url}/v1"
    body["tools"]["http_request"] = {"enabled": True} if http_enabled else {"enabled": False}
    if allowed is not _UNSET:
        body["tools"]["allowed"] = allowed
    body["channels"] = [
        {
            "name": "wecom-main",
            "channel_type": "wecom",
            "enabled": True,
            "settings": {
                "bot_id": "bot-1",
                "allowed_users": ["zhangsan"],
                "require_mention": False,
                "max_segment_chars": 800,
                "write_approval_required": True,
                "heartbeat_seconds": 3.0,
                "reconnect_max_seconds": 3.0,
                "long_connection_url": "ws://127.0.0.1:9",
                "secret_env": "",
            },
        }
    ]
    return body


def _build_app(tmp_path: Path, llm_url: str, **kwargs: Any):  # noqa: ANN202
    root = tmp_path / "rt"
    store = RuntimeStateStore(root)
    body = _default_body(llm_url, **kwargs)
    store.apply_config(
        version_id="v-tools-allowed",
        version_no=1,
        sha256="tools-allowed",
        change_class="component_restart",
        body=body,
    )
    return create_app(store=store, state_dir=str(root), enable_channels=True), root


async def _run_channel(app, text: str = "帮我查一下接口"):  # noqa: ANN001, ANN202
    runner = app.state.channel_manager._approval_runner
    return await runner(SESSION_KEY, text, ChannelRunContext())


def _llm_tools() -> set[str]:
    """mock-llm 真实收到的工具 Schema（按工具名）。"""
    if not mock_llm.app.state.requests:
        return set()
    request = mock_llm.app.state.requests[0]["body"]
    return {tool["function"]["name"] for tool in request.get("tools") or []}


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


# --------------------------------------------------------------------------- T1 三态（解析器）
def test_t1_resolve_authorized_tools_tristate() -> None:
    """``None``（无限制）/ ``[]``（全禁）/ ``[names]``（白名单）三者不可互换（M-02）。"""
    # 键缺失 = 未配置 = 不做工具级限制
    assert resolve_authorized_tools({}) is None
    assert resolve_authorized_tools({"tools": {}}) is None
    assert resolve_authorized_tools(None) is None
    # 显式 null = 同样「不限制」（runtime 侧允许，Console 侧 JSON Schema 另说，见 T2）
    assert resolve_authorized_tools({"tools": {"allowed": None}}) is None
    # 显式空列表 = 白名单空集 = 全部禁用（**不是** fail-open）
    assert resolve_authorized_tools({"tools": {"allowed": []}}) == frozenset()
    # 白名单
    assert resolve_authorized_tools({"tools": {"allowed": ["http_request", "local_exec"]}}) == {
        "http_request",
        "local_exec",
    }
    # denied 缺省/空列表都等于「没有禁止项」
    assert resolve_denied_tools({}) == frozenset()
    assert resolve_denied_tools({"tools": {"denied": []}}) == frozenset()


# --------------------------------------------------------------------------- T2 默认值
def test_t2_default_config_is_unrestricted_and_valid() -> None:
    """公司默认配置＝**不限制**工具，且仍是合法配置（不能被自己的 schema 拒）。"""
    body = default_runtime_config()
    tools = body["tools"]
    # 关键断言：默认**不得**携带 ``allowed``（旧缺陷就是 ``allowed: []``）
    assert "allowed" not in tools or tools.get("allowed") is None, tools
    assert resolve_authorized_tools(body) is None, "默认配置不得对工具做白名单限制"
    # denied 保持 []：没有禁止项，语义正确
    assert tools.get("denied") == []
    assert resolve_denied_tools(body) == frozenset()
    # 默认配置必须仍然合规（省键而不是写非法值）
    assert schema_errors(body) == []
    assert config_errors(body) == []


def test_t2b_explicit_empty_allowed_is_still_schema_valid() -> None:
    """``allowed=[]`` 仍是**合法**配置（管理员显式「全禁」意图必须能表达）。"""
    body = default_runtime_config()
    body["tools"]["allowed"] = []
    assert config_errors(body) == []
    assert resolve_authorized_tools(body) == frozenset()


# --------------------------------------------------------------------------- T3 三态（Selector）
def _specs() -> list[ToolSpec]:
    return [
        ToolSpec(name="http_request", description="http", parameters={"type": "object"}),
        ToolSpec(name="local_exec", description="exec", parameters={"type": "object"}),
    ]


def test_t3_selector_tristate() -> None:
    """``ToolSelector`` 对三态的同源解释（未授权工具连 Schema 都进不去）。"""
    names = [spec.name for spec in _specs()]

    unrestricted = ToolSelector(authorized=None, denied=())
    assert unrestricted.explain(_specs()).names == sorted(names)

    banned = ToolSelector(authorized=frozenset(), denied=())
    result = banned.explain(_specs())
    assert result.names == []
    assert result.excluded == {"http_request": "not_authorized", "local_exec": "not_authorized"}

    whitelisted = ToolSelector(authorized=frozenset({"http_request"}), denied=())
    assert whitelisted.explain(_specs()).names == ["http_request"]

    # denied 在任何一态下都优先
    denied = ToolSelector(authorized=None, denied=frozenset({"local_exec"}))
    assert denied.explain(_specs()).names == ["http_request"]


# --------------------------------------------------------------------------- T4 目录级
async def test_t4_catalog_follows_tristate() -> None:
    """通道目录口径：默认（无 allowed）→ 下发；``[]`` → 全禁；``[names]`` → 白名单。"""
    base = {"tools": {"http_request": {"enabled": True}}}

    default_names = {item["name"] for item in await build_channel_tool_payloads(base)}
    assert default_names == {"http_request"}, default_names

    banned = {"tools": {**base["tools"], "allowed": []}}
    assert await build_channel_tool_payloads(banned) == [], "显式 [] 必须全禁（fail-closed）"

    whitelisted = {"tools": {**base["tools"], "allowed": ["local_exec"]}}
    assert await build_channel_tool_payloads(whitelisted) == [], "白名单外工具不得下发"

    allowed_self = {"tools": {**base["tools"], "allowed": ["http_request"]}}
    assert {item["name"] for item in await build_channel_tool_payloads(allowed_self)} == {
        "http_request"
    }


# --------------------------------------------------------------------------- T5 存量配置
def test_t5_legacy_stored_allowed_empty_still_bans_all() -> None:
    """存量配置兼容：已落库的 ``allowed=[]`` 合并后**仍然全禁**（不擅自改存量）。"""
    legacy_body = default_runtime_config()
    legacy_body["tools"]["allowed"] = []
    legacy_body["tools"]["http_request"] = {"enabled": True}

    # Console 的生效配置路径：global → runtime_group → runtime 深合并
    layers = [
        config_merge.ConfigLayer(scope_type="global", scope_id="", body=legacy_body),
        config_merge.ConfigLayer(
            scope_type="runtime", scope_id="rt-1", body={"tools": {"http_request": {"enabled": True}}}
        ),
    ]
    effective = config_merge.resolve_effective_config(layers)
    assert effective["tools"]["allowed"] == [], effective["tools"]
    assert resolve_authorized_tools(effective) == frozenset(), "存量 [] 仍须全禁"
    # 存量配置依旧合法（不需要数据迁移）
    assert config_errors(effective) == []


# --------------------------------------------------------------------------- T6 before：DSML → unresolved
async def test_t6_dsml_is_unresolved_when_allowed_empty(
    llm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**证伪 before**：默认配置形态是 ``allowed=[]`` 时，启用 HTTP 工具也 0 下发。

    模型拿不到 tools，只能把调用写成 DSML 文本 → 本轮 `unresolved_tool_intent`
    （真实产品现象：工具没执行、用户被告知未完成）。
    """
    monkeypatch.setattr(mock_llm, "DEFAULT_ANSWER", DSML_TEXT)
    app, root = _build_app(tmp_path, llm.url, http_enabled=True, allowed=[])
    result = await _run_channel(app)

    assert _llm_tools() == set(), "白名单空集下模型不得看到任何工具"
    assert result.succeeded is False, (result.state, result.stop_reason, result.reply)
    assert result.stop_reason == "unresolved_tool_intent", result.stop_reason
    assert str(result.error or "").startswith("UNRESOLVED_TOOL_INTENT"), result.error
    # 没有任何工具被执行（审计无事件）
    assert _audit_events(root) == [], _audit_events(root)
    # DSML 原文保留，不静默丢弃
    assert "DSML" in (result.reply or ""), result.reply


# --------------------------------------------------------------------------- T7 after：下发 + 真实执行
async def test_t7_default_config_delivers_and_executes_http_request(
    llm: Any, tmp_path: Path
) -> None:
    """**修复 after**：默认配置（无 ``allowed``）+ ``http_request.enabled=true``。

    Schema 真实下发 ``http_request``（以及默认启用的 ``local_exec``），模型的结构化
    tool_call 被**真实路由到执行器**：工具审计落盘（目标用环回地址，SSRF 闸门拦下不
    出网 —— 这是执行过的证据，不是「假装成功」）。
    """
    app, root = _build_app(tmp_path, llm.url, http_enabled=True)
    _call_tool("http_request", {"method": "GET", "url": "http://127.0.0.1:9/status?q=x"})
    result = await _run_channel(app)

    delivered = _llm_tools()
    assert "http_request" in delivered, f"默认配置必须下发 http_request：{sorted(delivered)}"
    assert "local_exec" in delivered, f"默认配置必须下发 local_exec：{sorted(delivered)}"
    assert result.succeeded is True, (result.stop_reason, result.error, result.user_message)
    assert result.stop_reason != "unresolved_tool_intent", result.stop_reason

    events = [item for item in _audit_events(root) if item.get("tool") == "http_request"]
    assert len(events) == 1, events
    assert events[0]["session_key"] == SESSION_KEY
    assert str(events[0]["error_code"]).startswith("HTTP_BLOCKED"), events[0]


async def test_t7b_dsml_with_delivered_tools_is_not_silently_completed(
    llm: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：工具**已下发**时，模型仍写 DSML → 不被当最终答复（仍显式可判定）。

    这条与 T6 成对：同样是 DSML 原文，差别只在「工具有没有下发」。修复后工具下发，
    DSML 里的 ``http_request`` 会被解析成结构化调用并走审批/执行链路，绝不再
    「静默 COMPLETED」。
    """
    monkeypatch.setattr(mock_llm, "DEFAULT_ANSWER", DSML_TEXT)
    app, root = _build_app(tmp_path, llm.url, http_enabled=True)
    result = await _run_channel(app)

    assert "http_request" in _llm_tools(), _llm_tools()
    # 解析成功 → 真实执行（审计有 http_request 事件），不是「未完成」
    assert result.stop_reason != "unresolved_tool_intent", (result.stop_reason, result.error)
    tools = [item.get("tool") for item in _audit_events(root)]
    assert "http_request" in tools, tools
