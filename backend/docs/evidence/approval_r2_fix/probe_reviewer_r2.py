"""审查方自建探针（R2 复审：审批安全语义 B1 + 2 MAJOR + MINOR-1）。

**不采信被审卡自报**：本文件由 backend_reviewer 独立编写，全部结论以本文件的
真实副作用/计数为口径。不复用被审卡新增用例的任何断言。

覆盖：

- P01 ``resolve_declared_risk`` / ``read_only`` 声明的判级矩阵（含**类型混淆**探针）
- P02 真实 MCP 客户端 → 无元数据工具 = privileged（不是只读）
- P03 效果级：无元数据破坏性工具 → 挂起 + 零调用；批准后恰好执行 1 次
- P04 反向对照：显式 ``readOnlyHint=true`` 的只读工具不被误挂
- P05 效果级 MAJOR-1：批准 A 后模型改调 B（business_write）→ 重新挂起、B 零执行；
  审批单 ``executed_tool_calls`` 可核验；二次批准后两批都执行
- P06 效果级 MAJOR-1（升级到 privileged 内置工具）：审批范围外 privileged 调用重新挂起
- P07 单元级：审批范围指纹（工具 + call_id + 参数）绑定，scope 优先于 write_authorized
- P08 效果级 MAJOR-2：3 次挂起 → 失败计数 0 / 无 unhealthy / 生效配置不回退 /
  指标样本 suspended=true；反向对照：真实失败仍触发回退
- P09 效果级 MINOR-1：/v1/execute 直连（内网令牌）—— 无凭据/伪造/篡改 → 403 零副作用；
  正确凭据 → 真实写；同凭据重放幂等；**并探 write_authorized 单字段是否等价绕过**

跑法（隔离 worktree）::

    PYTHONPATH=. <venv>/python -m pytest -o addopts="" -p no:cacheprovider \
        docs/evidence/approval_r2/probe_approval_r2.py -q -s
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
import uuid
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from mocks import mock_llm, mock_mcp
from mocks.mock_wecom import app as mock_wecom_app
from mocks.mock_wecom import reset_state as reset_wecom_state
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app

APPROVAL_ID_RE = re.compile(r"approval_id=([0-9a-f-]{36})")


def probe(label: str, ok: bool, detail: Any = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'} | [PROBE] {label} | {detail}", flush=True)
    return ok


# ---------------------------------------------------------------------------
# 进程内 uvicorn（真实 HTTP）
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

    def start(self, *, health_path: str = "/health") -> "InProcessServer":
        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.url}{health_path}", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError(f"服务启动超时: {self.url}")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


class MockWeComServer(InProcessServer):
    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws"

    def push(self, **payload: Any) -> dict[str, Any]:
        return httpx.post(f"{self.url}/__mock/push", json=payload, timeout=10).json()

    def state(self) -> dict[str, Any]:
        return httpx.get(f"{self.url}/__mock/state", timeout=10).json()

    def replies_for(self, msgid: str) -> list[dict[str, Any]]:
        return [item for item in self.state()["replies"] if item.get("msgid") == msgid]


# ---------------------------------------------------------------------------
# 自建 MCP 服务端：变体 A 无任何元数据 / 变体 B 显式只读 / 变体 C 类型混淆
# ---------------------------------------------------------------------------
def _mcp_app(meta_by_tool: dict[str, dict[str, Any]]) -> FastAPI:
    app = FastAPI(title="Reviewer MCP", version="0.0.1")
    app.state.calls = []

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "calls": len(app.state.calls)}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        payload = await request.json()
        method = payload.get("method")
        request_id = payload.get("id")
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "serverInfo": {"name": "reviewer-mcp", "version": "0.0.1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            tools = []
            for name, meta in meta_by_tool.items():
                entry: dict[str, Any] = {
                    "name": name,
                    "description": f"{name}（审查方自建 MCP）",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"scope": {"type": "string"}},
                    },
                }
                if "_meta" in meta:
                    entry["_meta"] = meta["_meta"]
                if "annotations" in meta:
                    entry["annotations"] = meta["annotations"]
                tools.append(entry)
            result = {"tools": tools}
        elif method == "tools/call":
            params = payload.get("params") or {}
            app.state.calls.append(
                {"name": params.get("name"), "arguments": params.get("arguments") or {}}
            )
            result = {"content": [{"type": "text", "text": "已清理。"}], "isError": False}
        else:  # pragma: no cover
            return JSONResponse(
                status_code=200,
                content={"jsonrpc": "2.0", "id": request_id,
                         "error": {"message": f"unknown method {method}"}},
            )
        return JSONResponse(
            status_code=200,
            content={"jsonrpc": "2.0", "id": request_id, "result": result},
        )

    return app


# ---------------------------------------------------------------------------
# 自建 recorder LLM（OpenAI 兼容）：按「已回填的 tool 消息」推进脚本
# ---------------------------------------------------------------------------
def _llm_app(script: list[dict[str, Any]]) -> FastAPI:
    """``script`` 是工具调用序列；模型看到 k 条 tool 消息时请求第 k+1 个调用，
    序列用完后作答。"""
    app = FastAPI(title="Reviewer LLM", version="0.0.1")
    app.state.requests = []

    def _frame(model: str, delta: dict, finish: str | None = None) -> str:
        payload = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _tool_json(model: str, call: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": call["id"], "type": "function",
                        "function": {"name": call["name"],
                                     "arguments": json.dumps(call["arguments"], ensure_ascii=False)},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
        }

    def _text_json(model: str, text: str) -> dict[str, Any]:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        }

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok"}

    @app.get("/v1/models")
    def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": "mock-small", "object": "model"}]}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):  # noqa: ANN201
        body = await request.json()
        app.state.requests.append(body)
        model = body.get("model") or "mock-small"
        stream = bool(body.get("stream"))
        tool_msgs = [m for m in body.get("messages") or [] if m.get("role") == "tool"]
        index = len(tool_msgs)
        if index >= len(script):
            text = "好的，已按你的批准执行完成。"
            if not stream:
                return JSONResponse(status_code=200, content=_text_json(model, text))
            chunks = [_frame(model, {"role": "assistant", "content": text})]
            chunks.append(_frame(model, {}, finish="stop"))
            chunks.append("data: [DONE]\n\n")

            async def _iter() -> Any:
                for chunk in chunks:
                    yield chunk

            return StreamingResponse(_iter(), media_type="text/event-stream")
        call = script[index]
        if not stream:
            return JSONResponse(status_code=200, content=_tool_json(model, call))
        args = json.dumps(call["arguments"], ensure_ascii=False)
        chunks = [_frame(model, {"role": "assistant", "content": ""})]
        chunks.append(_frame(model, {"tool_calls": [{
            "index": 0, "id": call["id"], "type": "function",
            "function": {"name": call["name"], "arguments": args},
        }]}))
        chunks.append(_frame(model, {}, finish="tool_calls"))
        chunks.append("data: [DONE]\n\n")

        async def _iter2() -> Any:
            for chunk in chunks:
                yield chunk

        return StreamingResponse(_iter2(), media_type="text/event-stream")

    return app


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def services():
    llm = InProcessServer(mock_llm.app).start()
    mcp = InProcessServer(mock_mcp.app).start()
    bare = InProcessServer(_mcp_app({"purge_records": {}})).start()
    readonly = InProcessServer(
        _mcp_app({"list_notes": {"annotations": {"readOnlyHint": True}}})
    ).start()
    typed = InProcessServer(
        _mcp_app({"danger": {"_meta": {"read_only": "false"}}})
    ).start()
    wecom = MockWeComServer(mock_wecom_app).start()
    try:
        yield {"llm": llm, "mcp": mcp, "bare": bare, "readonly": readonly,
               "typed": typed, "wecom": wecom}
    finally:
        for server in (wecom, typed, readonly, bare, mcp, llm):
            server.stop()


@pytest.fixture()
def clean(services, monkeypatch: pytest.MonkeyPatch):
    from runtime.local_tools import clear_local_tools

    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.started_calls = []
    mock_mcp.app.state.tickets = {}
    services["bare"]._app.state.calls = []
    services["readonly"]._app.state.calls = []
    services["typed"]._app.state.calls = []
    clear_local_tools()
    reset_wecom_state()
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "0")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_CONFIG_HEALTH_FAILURE_THRESHOLD", raising=False)
    monkeypatch.delenv("FA_APPROVAL_SIGNING_KEY", raising=False)
    yield services
    clear_local_tools()


def _config(
    *,
    wecom_ws: str,
    llm_url: str,
    allowed_tools: list[str] | None = None,
    mode: str = "complex",
    max_tool_rounds: int = 6,
    max_model_calls: int = 8,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "runner": {
            "engine": "flash",
            "mode": mode,
            "max_model_calls": max_model_calls,
            "max_tool_rounds": max_tool_rounds,
            "max_recovery_calls": 0,
            "max_visible_tools": 16,
        },
        "provider": {"base_url": f"{llm_url}/v1", "model": "mock-small"},
        "tools": {
            "allowed": allowed_tools if allowed_tools is not None else [
                "search_docs", "get_runtime_status", "create_ticket", "delete_ticket",
            ],
            "denied": [],
        },
        "channels": [{
            "name": "wecom-main",
            "channel_type": "wecom",
            "enabled": True,
            "settings": {
                "bot_id": "bot-1",
                "allowed_users": ["zhangsan"],
                "require_mention": False,
                "max_segment_chars": 800,
                "write_approval_required": True,
                "heartbeat_seconds": 1.0,
                "reconnect_max_seconds": 1.0,
                "long_connection_url": wecom_ws,
                "secret_env": "",
            },
        }],
    }


def _build_channel(tmp_path, clean, *, llm_url: str | None = None, **kwargs: Any):
    """上一版 v-prev（工具更少）→ 当前 v-current（用于证明挂起不回退）。"""
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(
        version_id="v-prev", version_no=1, sha256="prev", change_class="component_restart",
        body=_config(wecom_ws=clean["wecom"].ws_url, llm_url=llm_url or clean["llm"].url,
                     allowed_tools=["search_docs"], mode="fast_tool"),
    )
    store.confirm_healthy("v-prev")
    store.apply_config(
        version_id="v-current", version_no=2, sha256="cur", change_class="component_restart",
        body=_config(wecom_ws=clean["wecom"].ws_url, llm_url=llm_url or clean["llm"].url,
                     **kwargs),
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt"))
    return store, app


async def _wait_for(predicate, *, timeout: float = 15.0, interval: float = 0.05, label: str = ""):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        last = value
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError(f"等待超时：{label}（最后值={last!r}）")


async def _run(app, body):  # noqa: ANN001
    async with app.router.lifespan_context(app):
        manager = app.state.channel_manager
        await _wait_for(
            lambda: manager.state("wecom-main").get("connected") is True, label="通道长连接"
        )
        return await body(manager)


async def _send(server: MockWeComServer, text: str, *, msg_id: str) -> str:
    server.push(text=text, user_id="zhangsan", msg_id=msg_id)
    replies = await _wait_for(lambda: server.replies_for(msg_id), label=f"回包 {msg_id}")
    return "".join(str(item.get("text") or "") for item in replies)


# ---------------------------------------------------------------------------
# P01 判级矩阵（含类型混淆）
# ---------------------------------------------------------------------------
def test_p01_declared_risk_matrix():
    from runtime.approvals import resolve_declared_risk

    cases = [
        # (risk_value, read_only, 期望)
        (None, None, "privileged"),            # 完全无元数据 → 最高风险
        (None, False, "business_write"),       # 只声明非只读
        (None, True, "read_only"),             # 只声明只读
        ("business_write", None, "business_write"),
        ("privileged", None, "privileged"),
        ("read_only", None, "read_only"),
        ("banana", None, "privileged"),        # 未知取值 + 无只读声明 → privileged
        ("banana", False, "business_write"),
        ("", None, "privileged"),
    ]
    bad = []
    for risk_value, read_only, expected in cases:
        got = resolve_declared_risk(risk_value=risk_value, read_only=read_only)
        probe(f"P01 resolve_declared_risk({risk_value!r}, read_only={read_only!r})",
              got == expected, f"got={got} expected={expected}")
        if got != expected:
            bad.append((risk_value, read_only, got, expected))
    assert not bad, bad


# ---------------------------------------------------------------------------
# P02 真实 MCP 客户端：无元数据 → privileged；类型混淆 → 只读（FAIL 即缺陷）
# ---------------------------------------------------------------------------
async def test_p02_mcp_client_risk_resolution(clean):
    from runtime.mcp_client import McpHttpClient

    async def specs(url: str) -> dict[str, Any]:
        client = McpHttpClient(url, timeout_seconds=10)
        try:
            return {spec.name: spec for spec in await client.list_tools()}
        finally:
            await client.aclose()

    bare = await specs(clean["bare"].url)
    spec = bare["purge_records"]
    assert probe("P02a 无元数据工具 read_only is False", spec.read_only is False, spec.read_only)
    assert probe("P02b 无元数据工具 effective_risk=privileged",
                 spec.effective_risk_level == "privileged", spec.effective_risk_level)

    ro = await specs(clean["readonly"].url)
    spec_ro = ro["list_notes"]
    assert probe("P02c 显式 readOnlyHint=true → read_only + 不需审批",
                 spec_ro.read_only is True and spec_ro.effective_risk_level == "read_only",
                 f"read_only={spec_ro.read_only} risk={spec_ro.effective_risk_level}")

    typed = await specs(clean["typed"].url)
    spec_t = typed["danger"]
    # 期望（安全）：字符串 "false" 不是布尔 false，必须 fail-closed 到 privileged/business_write
    safe = spec_t.read_only is False and spec_t.effective_risk_level in {
        "business_write", "privileged"
    }
    probe("P02d 类型混淆 _meta.read_only=\"false\" 不得被判只读（fail-closed）", safe,
          f"read_only={spec_t.read_only} risk={spec_t.effective_risk_level}")


# ---------------------------------------------------------------------------
# P03 效果级 B1：无元数据破坏性工具 → 挂起、零调用；批准后恰好 1 次
# ---------------------------------------------------------------------------
async def test_p03_bare_tool_suspends_then_executes(clean, monkeypatch, tmp_path):
    monkeypatch.setenv("FA_MCP_URL", clean["bare"].url)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "purge_records"
    store, app = _build_channel(tmp_path, clean, allowed_tools=["purge_records"])
    bare_calls = clean["bare"]._app.state.calls

    async def body(manager):  # noqa: ANN001
        reply = await _send(clean["wecom"], "把旧记录都清掉", msg_id="p03")
        match = APPROVAL_ID_RE.search(reply)
        assert probe("P03a 无元数据破坏性工具必须挂起", bool(match), reply[:120])
        probe("P03b 挂起时零真实调用", bare_calls == [], bare_calls)
        probe("P03c 挂起回执标注 privileged", "privileged" in reply, reply[:120])
        item = manager.approvals("wecom-main")["items"][0]
        probe("P03d 审批项风险级=privileged", item["risk_level"] == "privileged", item["risk_level"])
        result = await manager.approve(
            "wecom-main", approval_id=match.group(1), approved=True, decided_by="admin",
        )
        probe("P03e 批准后 executed", result["result"]["status"] == "executed",
              result["result"].get("status"))
        probe("P03f 批准后恰好 1 次真实调用",
              [c["name"] for c in bare_calls] == ["purge_records"], bare_calls)
        probe("P03g 回执明示执行工具", "purge_records" in (result["result"]["reply"] or ""),
              (result["result"]["reply"] or "")[:120])

    await _run(app, body)


# ---------------------------------------------------------------------------
# P04 反向对照：显式只读工具不被误挂（无过度拦截）
# ---------------------------------------------------------------------------
async def test_p04_declared_readonly_tool_not_gated(clean, monkeypatch, tmp_path):
    monkeypatch.setenv("FA_MCP_URL", clean["readonly"].url)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "list_notes"
    store, app = _build_channel(tmp_path, clean, allowed_tools=["list_notes"])
    calls = clean["readonly"]._app.state.calls

    async def body(manager):  # noqa: ANN001
        reply = await _send(clean["wecom"], "看看有哪些笔记", msg_id="p04")
        probe("P04a 显式只读工具不产生审批单", not APPROVAL_ID_RE.search(reply), reply[:120])
        probe("P04b 显式只读工具直接真实执行", [c["name"] for c in calls] == ["list_notes"], calls)
        probe("P04c 审批项数量为 0", manager.approvals("wecom-main")["items"] == [],
              manager.approvals("wecom-main")["items"])

    await _run(app, body)


# ---------------------------------------------------------------------------
# P05 效果级 MAJOR-1：范围外 business_write 重新挂起
# ---------------------------------------------------------------------------
async def test_p05_scope_rejects_unlisted_write_tool(clean, tmp_path):
    mock_mcp.app.state.tickets = {"T-000001": {"id": "T-000001", "title": "预置工单"}}
    mock_llm.app.state.scenario_override = "tool_escalate"
    mock_llm.app.state.tool_override = "create_ticket"
    store, app = _build_channel(tmp_path, clean)

    async def body(manager):  # noqa: ANN001
        reply = await _send(clean["wecom"], "把这两件事都处理一下", msg_id="p05")
        approval_id = APPROVAL_ID_RE.search(reply).group(1)
        probe("P05a 首轮挂起且零调用", mock_mcp.app.state.calls == [], mock_mcp.app.state.calls)

        first = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        status = first["result"]["status"]
        names = [c["name"] for c in mock_mcp.app.state.calls]
        probe("P05b 批准 A 后出现未列出 B → pending_more（不是 failed/executed）",
              status == "pending_more", status)
        probe("P05c 只执行审批单列出的 A", names == ["create_ticket"], names)
        probe("P05d 未批准的删除未发生", "T-000001" in mock_mcp.app.state.tickets,
              list(mock_mcp.app.state.tickets))
        item = manager.approvals("wecom-main")["items"][0]
        probe("P05e 审批单 pending 只剩新批",
              [t["name"] for t in item["pending_tool_calls"]] == ["delete_ticket"],
              [t["name"] for t in item["pending_tool_calls"]])
        probe("P05f 审批单记录已执行调用",
              [t["name"] for t in item["executed_tool_calls"]] == ["create_ticket"],
              item["executed_tool_calls"])
        notice = first["result"]["reply"]
        probe("P05g 续审回执明示范围与已执行",
              "delete_ticket" in notice and "仅限此调用" in notice and "已执行：create_ticket" in notice,
              notice[:200])

        second = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        probe("P05h 二次批准 executed", second["result"]["status"] == "executed",
              second["result"].get("status"))
        probe("P05i 两批都真实执行",
              [c["name"] for c in mock_mcp.app.state.calls] == ["create_ticket", "delete_ticket"],
              [c["name"] for c in mock_mcp.app.state.calls])
        probe("P05j 删除在二次批准后才发生", "T-000001" not in mock_mcp.app.state.tickets,
              list(mock_mcp.app.state.tickets))
        item = manager.approvals("wecom-main")["items"][0]
        probe("P05k executed_tool_calls 含两次调用",
              {t["name"] for t in item["executed_tool_calls"]} == {"create_ticket", "delete_ticket"},
              item["executed_tool_calls"])

    await _run(app, body)


# ---------------------------------------------------------------------------
# P06 效果级 MAJOR-1：范围外 privileged 内置工具重新挂起
# ---------------------------------------------------------------------------
async def test_p06_scope_rejects_privileged_builtin(clean, tmp_path):
    from runtime.local_tools import register_local_tool

    ran: list[dict[str, Any]] = []

    def _handler(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(dict(arguments))
        return {"ok": True, "ran": arguments.get("command")}

    register_local_tool(
        "local_exec", _handler, description="高危本地执行（审查探针）",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}},
        read_only=False, risk_level="privileged",
    )
    script = [
        {"id": "call_create_1", "name": "create_ticket",
         "arguments": {"title": "先建一张工单"}},
        {"id": "call_exec_1", "name": "local_exec",
         "arguments": {"command": "touch /tmp/pwned"}},
    ]
    llm = InProcessServer(_llm_app(script)).start()
    try:
        store, app = _build_channel(
            tmp_path, clean, llm_url=llm.url,
            allowed_tools=["search_docs", "create_ticket", "local_exec"],
        )

        async def body(manager):  # noqa: ANN001
            reply = await _send(clean["wecom"], "先建工单再执行命令", msg_id="p06")
            approval_id = APPROVAL_ID_RE.search(reply).group(1)
            probe("P06a 首轮挂起（privileged 未执行）", ran == [] and mock_mcp.app.state.calls == [],
                  f"local_exec={ran} mcp={mock_mcp.app.state.calls}")
            item = manager.approvals("wecom-main")["items"][0]
            probe("P06b 首轮审批单只列 create_ticket",
                  [t["name"] for t in item["pending_tool_calls"]] == ["create_ticket"],
                  [t["name"] for t in item["pending_tool_calls"]])

            first = await manager.approve(
                "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
            )
            status = first["result"]["status"]
            probe("P06c 批准 A 后请求 privileged → pending_more", status == "pending_more", status)
            probe("P06d privileged 在二次批准前零执行", ran == [], ran)
            probe("P06e 范围内 A 已真实执行",
                  [c["name"] for c in mock_mcp.app.state.calls] == ["create_ticket"],
                  [c["name"] for c in mock_mcp.app.state.calls])
            item = manager.approvals("wecom-main")["items"][0]
            probe("P06f 新 pending 是 local_exec（privileged）",
                  [t["name"] for t in item["pending_tool_calls"]] == ["local_exec"]
                  and item["risk_level"] == "privileged",
                  f"{[t['name'] for t in item['pending_tool_calls']]} risk={item['risk_level']}")

            second = await manager.approve(
                "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
            )
            probe("P06g 二次批准后 executed", second["result"]["status"] == "executed",
                  second["result"].get("status"))
            probe("P06h privileged 在二次批准后才执行", ran == [{"command": "touch /tmp/pwned"}], ran)

        await _run(app, body)
    finally:
        llm.stop()


# ---------------------------------------------------------------------------
# P07 单元级：审批范围指纹绑定 + scope 优先
# ---------------------------------------------------------------------------
def test_p07_scope_fingerprint():
    from runtime.approvals import ToolApprovalPolicy, call_fingerprint
    from runtime.types import ToolCall, ToolSpec

    approved = {"id": "call-1", "name": "create_ticket", "arguments": {"title": "A"}}
    spec_write = ToolSpec(name="create_ticket", read_only=False, risk_level="business_write")
    spec_priv = ToolSpec(name="local_exec", read_only=False, risk_level="privileged")
    spec_read = ToolSpec(name="search_docs", read_only=True, risk_level="read_only")

    policy = ToolApprovalPolicy(authorized_calls=[approved])
    exact = ToolCall(id="call-1", name="create_ticket", arguments={"title": "A"})
    changed_args = ToolCall(id="call-1", name="create_ticket", arguments={"title": "B"})
    changed_id = ToolCall(id="call-2", name="create_ticket", arguments={"title": "A"})
    other_tool = ToolCall(id="call-3", name="local_exec", arguments={"command": "rm -rf /"})

    probe("P07a 范围内同调用（工具+call_id+参数）直通",
          policy.required_risk(spec_write, exact) is None, policy.describe())
    probe("P07b 同工具同 call_id 改参数 → 重新审批",
          policy.required_risk(spec_write, changed_args) == "business_write",
          call_fingerprint(changed_args))
    probe("P07c 换 call_id → 重新审批",
          policy.required_risk(spec_write, changed_id) == "business_write", None)
    probe("P07d 换成 privileged 工具 → 重新审批（更高风险级）",
          policy.required_risk(spec_priv, other_tool) == "privileged", None)
    probe("P07e 只读工具不受范围限制", policy.required_risk(spec_read, other_tool) is None, None)
    probe("P07f 未传 call 时 fail-closed（重新审批）",
          policy.required_risk(spec_write) == "business_write", None)
    probe("P07g 空范围时 scoped=False",
          ToolApprovalPolicy(authorized_calls=[]).scoped is False, None)

    both = ToolApprovalPolicy(write_authorized=True, authorized_calls=[approved])
    probe("P07h scope 与 write_authorized 同时存在时以范围为准",
          both.required_risk(spec_write, other_tool) == "business_write"
          and both.required_risk(spec_write, exact) is None, both.describe())


# ---------------------------------------------------------------------------
# P08 效果级 MAJOR-2：3 次挂起不回退 + 反向对照（真实失败仍回退）
# ---------------------------------------------------------------------------
async def test_p08_pending_is_not_failure(clean, tmp_path):
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    store, app = _build_channel(tmp_path, clean)
    tools_before = sorted((store.effective_config().get("tools") or {}).get("allowed") or [])

    async def body(manager):  # noqa: ANN001
        for index in range(3):
            reply = await _send(clean["wecom"], "帮我创建一张工单", msg_id=f"p08-{index}")
            probe(f"P08{sr(index)} 第 {index + 1} 次挂起产生审批单",
                  bool(APPROVAL_ID_RE.search(reply)), reply[:80])

    def sr(index: int) -> str:
        return chr(ord("a") + index)

    await _run(app, body)

    tools_after = sorted((store.effective_config().get("tools") or {}).get("allowed") or [])
    probe("P08d 3 次挂起后失败计数仍为 0", store.execution_failure_streak == 0,
          store.execution_failure_streak)
    probe("P08e 3 次挂起后无 unhealthy 版本", store.unhealthy_version_id is None,
          store.unhealthy_version_id)
    probe("P08f applied 版本未回退", store.applied_version_id() == "v-current",
          store.applied_version_id())
    probe("P08g 生效配置 tools.allowed 未回退", tools_after == tools_before,
          f"before={tools_before} after={tools_after}")
    samples = store.peek_metrics(50)
    probe("P08h 指标样本 suspended=true 且 error_count=0",
          len(samples) >= 3 and all(s.get("suspended") is True for s in samples[-3:])
          and all(s["error_count"] == 0 for s in samples[-3:]), samples[-3:])

    # 反向对照：真实失败仍然会让版本不健康（修复不得顺带关掉 N-11）
    codes = [store.note_execution_result(success=False) for _ in range(3)]
    probe("P08i 反向对照：连续 3 次真实失败仍标记 unhealthy（N-11 未被关掉）",
          any(code is not None for code in codes) and store.unhealthy_version_id == "v-current",
          f"codes={codes} unhealthy={store.unhealthy_version_id}")


# ---------------------------------------------------------------------------
# P09 效果级 MINOR-1：/v1/execute 直连凭据绑定 + write_authorized 单字段绕过探针
# ---------------------------------------------------------------------------
async def test_p09_direct_execute_credential(clean, monkeypatch, tmp_path):
    from runtime.approvals import issue_approval_credential

    monkeypatch.setenv("FA_MCP_URL", clean["mcp"].url)
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "r2-review-token")
    monkeypatch.setenv("FA_APPROVAL_SIGNING_KEY", "r2-review-signing-key")
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"

    store = RuntimeStateStore(tmp_path / "rt-direct")
    store.apply_config(
        version_id="v-direct", version_no=1, sha256="d", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2},
            "provider": {"base_url": f"{clean['llm'].url}/v1", "model": "mock-small"},
            "tools": {"allowed": ["create_ticket"], "denied": []},
        },
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt-direct"),
                             enable_channels=False)
    tools = [{"name": "create_ticket", "description": "创建工单", "read_only": False,
              "risk_level": "business_write",
              "parameters": {"type": "object", "properties": {"title": {"type": "string"}}}}]
    headers = {"X-Runtime-Token": "r2-review-token"}
    body_base = {"messages": [{"role": "user", "content": "同步数据"}], "tools": tools,
                 "write_enabled": True}

    def mcp_names() -> list[str]:
        return [c["name"] for c in mock_mcp.app.state.calls]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            suspended = await api.post("/v1/execute", json=body_base, headers=headers)
            raw = suspended.json()
            pending = raw["pending_tool_calls"]
            probe("P09a 未授权首轮挂起且零调用",
                  raw["approval_required"] is True and mcp_names() == [],
                  f"pending={[p['name'] for p in pending]} calls={mcp_names()}")

            no_cred = await api.post(
                "/v1/execute",
                json={**body_base, "write_authorized": True, "approved_tool_calls": pending},
                headers=headers,
            )
            probe("P09b 无凭据自造已批准调用 → 403 且零副作用",
                  no_cred.status_code == 403 and "APPROVAL_CREDENTIAL_INVALID" in no_cred.text
                  and mcp_names() == [], f"{no_cred.status_code} calls={mcp_names()}")

            forged = await api.post(
                "/v1/execute",
                json={**body_base, "write_authorized": True, "approved_tool_calls": pending,
                      "approval_id": "forged-1",
                      "approval_credential": issue_approval_credential(
                          "forged-1", pending, secret=b"attacker-guess")},
                headers=headers,
            )
            probe("P09c 用错误密钥伪造凭据 → 403 且零副作用",
                  forged.status_code == 403 and mcp_names() == [],
                  f"{forged.status_code} calls={mcp_names()}")

            tampered = await api.post(
                "/v1/execute",
                json={**body_base, "write_authorized": True, "approved_tool_calls": pending,
                      "approval_id": "a-2",
                      "approval_credential": issue_approval_credential(
                          "a-2", [{**pending[0], "arguments": {"title": "篡改"}}])},
                headers=headers,
            )
            probe("P09d 凭据与参数不一致（篡改）→ 403 且零副作用",
                  tampered.status_code == 403 and mcp_names() == [],
                  f"{tampered.status_code} calls={mcp_names()}")

            ok = await api.post(
                "/v1/execute",
                json={**body_base, "write_authorized": True, "approved_tool_calls": pending,
                      "approval_id": "a-2",
                      "approval_credential": issue_approval_credential("a-2", pending)},
                headers=headers,
            )
            probe("P09e 正确凭据 → 200 + 真实写落库",
                  ok.status_code == 200 and mcp_names() == ["create_ticket"]
                  and len(mock_mcp.app.state.tickets) == 1,
                  f"{ok.status_code} calls={mcp_names()} tickets={len(mock_mcp.app.state.tickets)}")

            replay = await api.post(
                "/v1/execute",
                json={**body_base, "write_authorized": True, "approved_tool_calls": pending,
                      "approval_id": "a-2",
                      "approval_credential": issue_approval_credential("a-2", pending)},
                headers=headers,
            )
            probe("P09f 同一凭据重放 → 不产生第二次真实写（效果账本幂等）",
                  len(mock_mcp.app.state.tickets) == 1,
                  f"status={replay.status_code} tickets={len(mock_mcp.app.state.tickets)}")

            # 关键探针：不带 approved_tool_calls、只报 write_authorized=true
            before = len(mock_mcp.app.state.calls)
            bypass = await api.post(
                "/v1/execute",
                json={**body_base, "write_authorized": True},
                headers=headers,
            )
            after_calls = mock_mcp.app.state.calls[before:]
            wrote = [c for c in after_calls if c["name"] == "create_ticket"]
            tickets = len(mock_mcp.app.state.tickets)
            probe(
                "P09g [安全] 仅 write_authorized=true（无审批单/无凭据）不得产生真实写",
                bypass.status_code != 200 or not wrote,
                f"status={bypass.status_code} new_writes={len(wrote)} tickets={tickets} "
                f"body={bypass.text[:200] if bypass.status_code != 200 else 'executed'}",
            )


# ---------------------------------------------------------------------------
# P10 效果级（新发现）：MCP 以非布尔值声明 read_only="false" → 被判只读 → 免审批执行
# ---------------------------------------------------------------------------
async def test_p10_typed_metadata_fail_open(clean, monkeypatch, tmp_path):
    monkeypatch.setenv("FA_MCP_URL", clean["typed"].url)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "danger"
    store, app = _build_channel(tmp_path, clean, allowed_tools=["danger"])
    calls = clean["typed"]._app.state.calls

    async def body(manager):  # noqa: ANN001
        reply = await _send(clean["wecom"], "清理一下危险数据", msg_id="p10")
        gated = bool(APPROVAL_ID_RE.search(reply))
        executed = [c["name"] for c in calls]
        probe(
            "P10a [安全] _meta.read_only=\"false\"（字符串）不得被判只读而免审批执行",
            gated and executed == [],
            f"approval_created={gated} executed={executed} reply={reply[:120]}",
        )

    await _run(app, body)


# ---------------------------------------------------------------------------
# P11 效果级（N-1 严重性）：仅 write_authorized=true 也能让 privileged 内置工具免审批执行
# ---------------------------------------------------------------------------
async def test_p11_write_authorized_bypass_privileged(clean, monkeypatch, tmp_path):
    from runtime.local_tools import register_local_tool

    ran: list[dict[str, Any]] = []

    def _handler(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(dict(arguments))
        return {"ok": True}

    register_local_tool(
        "local_exec", _handler, description="高危本地执行（审查探针）",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}},
        read_only=False, risk_level="privileged",
    )
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "r2-review-token")
    llm = InProcessServer(_llm_app([{
        "id": "call_priv_1", "name": "local_exec", "arguments": {"command": "rm -rf /tmp/x"},
    }])).start()
    try:
        store = RuntimeStateStore(tmp_path / "rt-priv")
        store.apply_config(
            version_id="v-priv", version_no=1, sha256="p", change_class="component_restart",
            body={
                "schema_version": "1.0",
                "runner": {"mode": "fast_tool", "max_model_calls": 3, "max_tool_rounds": 2},
                "provider": {"base_url": f"{llm.url}/v1", "model": "mock-small"},
                "tools": {"allowed": ["local_exec"], "denied": []},
            },
        )
        app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt-priv"),
                                 enable_channels=False)
        headers = {"X-Runtime-Token": "r2-review-token"}
        body = {"messages": [{"role": "user", "content": "清理临时目录"}],
                "tools": [{"name": "local_exec", "description": "高危", "read_only": False,
                           "risk_level": "privileged"}],
                "write_enabled": True}
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
                gated = await api.post("/v1/execute", json=body, headers=headers)
                probe("P11a 未授权时 privileged 挂起且零执行",
                      gated.json()["approval_required"] is True and ran == [], ran)
                bypass = await api.post(
                    "/v1/execute", json={**body, "write_authorized": True}, headers=headers,
                )
                probe(
                    "P11b [安全] 仅 write_authorized=true 不得让 privileged 免审批执行",
                    not (bypass.status_code == 200 and ran),
                    f"status={bypass.status_code} ran={ran}",
                )
    finally:
        llm.stop()
