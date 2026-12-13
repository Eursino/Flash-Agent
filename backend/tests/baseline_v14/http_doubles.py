"""FA-01 deterministic, in-process HTTP doubles. No external network is used."""
from __future__ import annotations

import json
import random
import secrets
import socket
import threading
import time
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

PROFILE_MARKER = "FA01_PROFILE_MARKER_7f3a"
CUSTOMER_ID = "C42"
CUSTOMER_NAME = "松岚贸易"


def make_erp_app(*, variant: str = "ok", seed: int | None = None) -> FastAPI:
    app = FastAPI(title="FA01 read-only ERP double")
    app.state.variant = variant
    app.state.contract_no = (
        f"PO-{random.Random(seed).randrange(10**8):08d}"
        if seed is not None else f"PO-{secrets.randbelow(10**8):08d}"
    )
    app.state.rpc_methods = []
    app.state.calls = []
    app.state.seed = seed

    @app.post("/mcp")
    async def rpc(request: Request) -> Any:
        payload = await request.json()
        method = str(payload.get("method") or "")
        app.state.rpc_methods.append(method)
        params = payload.get("params") or {}
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fa01-erp", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [
                {"name": "company_query_list", "description": "按客户名查客户 ID",
                 "inputSchema": {"type": "object", "properties": {
                     "customer_name": {"type": "string"}}, "required": ["customer_name"]},
                 "annotations": {"readOnlyHint": True, "riskLevel": "read_only"}},
                {"name": "purchase_contract_list", "description": "按客户 ID 查合同",
                 "inputSchema": {"type": "object", "properties": {
                     "customer_id": {"type": "string"}}, "required": ["customer_id"]},
                 "annotations": {"readOnlyHint": True, "riskLevel": "read_only"}},
            ]}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            app.state.calls.append({"name": name, "arguments": arguments})
            if name == "company_query_list":
                if variant == "wrong_id":
                    content, structured = {"customer_id": "WRONG"}, {"error_code": "WRONG_ID"}
                elif variant == "ambiguous":
                    content, structured = {"customers": [{"id": "C42"}, {"id": "C43"}]}, {}
                elif arguments.get("customer_name") != CUSTOMER_NAME:
                    content, structured = {"customers": []}, {"error_code": "NOT_FOUND"}
                else:
                    content, structured = {"customers": [{"id": CUSTOMER_ID}]}, {}
            elif name == "purchase_contract_list":
                if variant == "no_contract":
                    content, structured = {"contracts": []}, {}
                elif arguments.get("customer_id") != CUSTOMER_ID:
                    content, structured = {"contracts": []}, {"error_code": "WRONG_ID"}
                else:
                    content = {"contracts": [{"contract_no": app.state.contract_no}]}
                    structured = {}
            else:
                return JSONResponse({"jsonrpc": "2.0", "id": payload.get("id"),
                                     "error": {"code": -32601, "message": "read-only fixture rejects tool"}})
            result = {"content": [{"type": "text", "text": json.dumps(content, ensure_ascii=False)}],
                      "structuredContent": structured, "isError": "error_code" in structured}
        else:
            return JSONResponse({"jsonrpc": "2.0", "id": payload.get("id"),
                                 "error": {"code": -32601, "message": "unsupported"}})
        return {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}

    return app


def _chunk(delta: dict[str, Any], finish: str | None = None) -> str:
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta,
                                               "finish_reason": finish}]}, ensure_ascii=False) + "\n\n"


def make_provider_app(*, stream_override: str | None = None) -> FastAPI:
    """Select actions only from the current visible tools and prior tool messages.

    stream_override is used solely by FA-04 characterization cases.
    """
    app = FastAPI(title="FA01 deterministic provider double")
    app.state.requests = []
    app.state.responses = []
    app.state.stream_override = stream_override
    app.state.reasoning_override = False

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Any:
        body = await request.json()
        app.state.requests.append(body)
        tools = [item.get("function", {}).get("name") for item in body.get("tools") or []]
        prior = [m for m in body.get("messages") or [] if m.get("role") == "tool"]
        prior_text = "\n".join(str(m.get("content") or "") for m in prior)
        tool_choice = body.get("tool_choice")
        chunks = [] if app.state.reasoning_override else [_chunk({"reasoning_content": "fa01-reasoning"})]
        action: tuple[str, dict[str, Any] | None] = ("text", None)
        if CUSTOMER_ID in prior_text and "contract_no" in prior_text:
            action = ("text", None)
        elif CUSTOMER_ID in prior_text:
            if "purchase_contract_list" in tools:
                action = ("purchase_contract_list", {"customer_id": CUSTOMER_ID})
            else:
                action = ("partial", None)
                chunks += [_chunk({"content": f"当前仅有客户 ID：{CUSTOMER_ID}"})]
        elif tool_choice == "none":
            action = ("text", None)
        elif "company_query_list" in tools:
            action = ("company_query_list", {"customer_name": CUSTOMER_NAME})
        else:
            action = ("text", None)
        if action[1] is not None:
            name, args = action
            call = {"id": f"fa01-{len(app.state.requests)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            chunks += [_chunk({"tool_calls": [call]}), _chunk({}, "tool_calls")]
        elif "contract_no" in prior_text:
            # Never embed a guessed constant: extract the actual ERP receipt.
            record = json.loads(prior[-1]["content"].splitlines()[-1])
            chunks += [_chunk({"content": record["contracts"][0]["contract_no"]})]
        elif action[0] == "partial":
            pass
        elif not tools:
            chunks += [_chunk({"content": "缺少查询工具"})]
        else:
            chunks += [_chunk({"content": f"当前仅有客户 ID：{CUSTOMER_ID}"})]
        override = app.state.stream_override
        finish = "length" if override == "length" else (
            "tool_calls" if action[1] is not None else "stop")
        reasoning_bytes = sum(
            len(str(delta.get("reasoning_content") or "").encode("utf-8"))
            for chunk in chunks for delta in [json.loads(chunk[6:])["choices"][0]["delta"]]
        )
        app.state.responses.append({
            "tool_calls": [action[0]] if action[1] is not None else [],
            "tool_call_arguments": [action[1]] if action[1] is not None else [],
            "finish_reason": None if override == "eof" else finish,
            "reasoning_bytes": reasoning_bytes,
        })
        if override != "eof":
            chunks.append(_chunk({}, finish))
        if override != "eof":
            chunks.append("data: [DONE]\n\n")
        return StreamingResponse(iter(chunks), media_type="text/event-stream")

    return app


class InProcessServer:
    def __init__(self, app: Any) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port,
                                                    log_level="error", lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "InProcessServer":
        self.thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.server.started:
                return self
            time.sleep(0.01)
        raise RuntimeError("FA01 in-process HTTP server failed to start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)
