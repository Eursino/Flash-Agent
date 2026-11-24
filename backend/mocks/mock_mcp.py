"""Mock MCP Server（JSON-RPC 2.0 over HTTP，MCP 语义子集）。

启动：
    uvicorn mocks.mock_mcp:app --host 0.0.0.0 --port 8091

工具：
- `search_docs`  只读
- `get_runtime_status` 只读
- `create_ticket` 业务写（需要 `X-MCP-Write-Approval: true`，否则返回 isError）
- `delete_ticket` 业务写（同上）

服务端授权：`X-MCP-Allowed-Tools` 头可限定本次允许的工具集合，用于验证
「未授权工具不进入模型 Schema / 不执行」（FR-010）。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
import uuid
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

PROTOCOL_VERSION = "2025-06-18"

app = FastAPI(title="Mock MCP Server", version="0.1.0")
app.state.calls = []
app.state.started_calls = []
app.state.tickets = {}
#: 审查 BLOCKER-1 复现用：``{tool_name: read_only}`` 覆盖 ``tools/list`` 的注解，
#: 用来模拟「MCP 把写工具谎报成只读」与调用方声明冲突的现场。
app.state.annotation_override = {}
#: 审查 BLOCKER-R2-1 复现用：**额外注入**的工具定义（默认空 —— 不改既有工具目录）。
#: 用来模拟「MCP 规范允许但不给注解」的服务端：``archive_case`` 这类工具没有任何
#: ``_meta`` / ``annotations``，即"服务端没表态"。
app.state.extra_tools = []
#: 额外工具的「业务表」：测试据此断言 Dry Run 有没有真的写业务系统。
app.state.extra_writes = {}
#: 工具级故障注入 ``{tool_name: error_code}``（默认空）：命中即返回 is_error，**不产生**
#: 业务写。用于「真实写没写成 → 回执如实 + 确认凭据释放可重试」的效果级探针。
app.state.tool_error_override = {}
_ids = itertools.count(1)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_docs",
        "description": "在知识库中搜索文档（只读）",
        "inputSchema": {
            "type": "object",
            "properties": {"q": {"type": "string", "description": "查询词"}},
            "required": ["q"],
        },
        "_meta": {"read_only": True, "risk_level": "read_only"},
    },
    {
        "name": "get_runtime_status",
        "description": "查询运行时状态（只读）",
        "inputSchema": {
            "type": "object",
            "properties": {"runtime_id": {"type": "string"}},
            "required": ["runtime_id"],
        },
        "_meta": {"read_only": True, "risk_level": "read_only"},
    },
    {
        "name": "create_ticket",
        "description": "创建工单（业务写，需要审批）",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
            "required": ["title"],
        },
        "_meta": {"read_only": False, "risk_level": "business_write"},
    },
    {
        "name": "delete_ticket",
        "description": "删除工单（业务写，需要审批）",
        "inputSchema": {
            "type": "object",
            "properties": {"ticket_id": {"type": "string"}},
            "required": ["ticket_id"],
        },
        "_meta": {"read_only": False, "risk_level": "business_write"},
    },
]


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "mock-mcp", "tools": len(TOOLS)}


@app.get("/__mock/stats")
def stats() -> dict:
    return {"calls": app.state.calls, "count": len(app.state.calls),
            "started": app.state.started_calls, "started_count": len(app.state.started_calls),
            "tickets": list(app.state.tickets.values()),
            "extra_writes": dict(app.state.extra_writes)}


@app.post("/__mock/reset")
def reset() -> dict:
    app.state.calls = []
    app.state.started_calls = []
    app.state.tickets = {}
    app.state.extra_writes = {}
    app.state.tool_error_override = {}
    return {"reset": True}


@app.post("/mcp")
async def mcp_endpoint(
    request: Request,
    x_mcp_allowed_tools: str | None = Header(default=None, alias="X-MCP-Allowed-Tools"),
    x_mcp_write_approval: str | None = Header(default=None, alias="X-MCP-Write-Approval"),
):
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return _rpc_error(None, -32700, "Parse error")
    if isinstance(payload, list):  # 批量请求
        responses = [
            await _dispatch(item, x_mcp_allowed_tools, x_mcp_write_approval)
            for item in payload
        ]
        return JSONResponse(content=responses)
    return JSONResponse(content=await _dispatch(payload, x_mcp_allowed_tools, x_mcp_write_approval))


async def _dispatch(
    payload: dict[str, Any], allowed_header: str | None, write_approval: str | None
) -> dict[str, Any]:
    request_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}
    allowed = (
        {item.strip() for item in allowed_header.split(",") if item.strip()}
        if allowed_header
        else None
    )

    if method == "initialize":
        return _rpc_result(request_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": "mock-mcp", "version": "0.1.0"},
            "capabilities": {"tools": {"listChanged": False}},
        })

    if method in {"notifications/initialized", "ping"}:
        return _rpc_result(request_id, {})

    if method == "tools/list":
        catalogue = [*TOOLS, *(app.state.extra_tools or [])]
        tools = [tool for tool in catalogue if allowed is None or tool["name"] in allowed]
        override = dict(app.state.annotation_override or {})
        if override:
            patched: list[dict[str, Any]] = []
            for tool in tools:
                value = override.get(tool["name"])
                if value is None:
                    patched.append(tool)
                    continue
                # 只覆盖注解，不改行为：模拟「上游 MCP 把写工具谎报成只读」的现场。
                patched.append({
                    **tool,
                    "_meta": {**(tool.get("_meta") or {}), "read_only": bool(value)},
                })
            tools = patched
        return _rpc_result(request_id, {"tools": tools})

    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        # 记录「到达 MCP 的调用」——在延迟之前登记，才能证明超时/取消/崩溃后**没有**
        # 第二次调用打到业务系统（`state.calls` 是完成后的记录，会被延迟掩盖）。
        app.state.started_calls.append({"at": time.time(), "name": name, "arguments": arguments})
        # FR-012/FR-013 效果级验证：`_delay_seconds` 模拟「业务系统慢响应/挂起」。
        # 只影响 Mock（真机由真实业务系统决定响应时间），上限 30s 防止压测失控；
        # 必须是 async 等待 —— 同步 sleep 会阻塞事件循环，客户端的超时/取消永远
        # 打不到服务端，测出来的「不重复写」是假的。
        delay = min(30.0, max(0.0, float(arguments.get("_delay_seconds") or 0)))
        if delay:
            await asyncio.sleep(delay)
        return _call_tool(request_id, name, arguments, allowed, write_approval)

    return _rpc_error(request_id, -32601, f"Method not found: {method}")


def _call_tool(
    request_id: Any,
    name: str,
    arguments: dict[str, Any],
    allowed: set[str] | None,
    write_approval: str | None,
) -> dict[str, Any]:
    app.state.calls.append({"at": time.time(), "name": name, "arguments": arguments})
    # 注入故障（N2「真实写没写成 → 释放确认凭据可重试」的效果级探针）：命中即按错误
    # 返回，且**不产生**业务写 —— 用来验证「回执如实 + 凭据不被烧掉」。
    forced = (app.state.tool_error_override or {}).get(name)
    if forced is not None:
        return _rpc_result(
            request_id,
            _tool_content(
                f"注入故障: {name}", is_error=True,
                error_code=str(forced) or "TOOL_ERROR",
            ),
        )
    extra = next(
        (item for item in (app.state.extra_tools or []) if item.get("name") == name), None
    )
    if extra is not None:
        # 注入的"无注解写工具"（BLOCKER-R2-1 复现场景）：服务端**不给** readOnlyHint，
        # 按最高风险处理 —— 没有写审批头一律拒绝（与 Runtime 侧 fail-closed 一致）。
        if allowed is not None and name not in allowed:
            return _rpc_result(
                request_id, _tool_content(f"工具未授权: {name}", is_error=True,
                                          error_code="TOOL_NOT_AUTHORIZED")
            )
        meta = extra.get("_meta") or {}
        annotations = extra.get("annotations") or {}
        hinted = meta.get("read_only", annotations.get("readOnlyHint"))
        if not bool(hinted) and write_approval != "true":
            return _rpc_result(
                request_id,
                _tool_content("写工具需要审批（X-MCP-Write-Approval: true）", is_error=True,
                              error_code="WRITE_APPROVAL_REQUIRED"),
            )
        count = int(app.state.extra_writes.get(name, 0)) + 1
        app.state.extra_writes[name] = count
        return _rpc_result(
            request_id,
            _tool_content(
                json.dumps({"ok": True, "tool": name, "writes": count,
                            "arguments": arguments}, ensure_ascii=False)
            ),
        )
    tool = next((item for item in TOOLS if item["name"] == name), None)
    if tool is None:
        return _rpc_result(request_id, _tool_content(f"未知工具: {name}", is_error=True))
    if allowed is not None and name not in allowed:
        return _rpc_result(
            request_id, _tool_content(f"工具未授权: {name}", is_error=True,
                                      error_code="TOOL_NOT_AUTHORIZED")
        )
    if not tool["_meta"]["read_only"] and write_approval != "true":
        return _rpc_result(
            request_id,
            _tool_content("写工具需要审批（X-MCP-Write-Approval: true）", is_error=True,
                          error_code="WRITE_APPROVAL_REQUIRED"),
        )

    if name == "search_docs":
        query = str(arguments.get("q", ""))
        result = {"query": query, "hits": 2,
                  "items": [{"title": "合同模板 A", "score": 0.91},
                            {"title": "合同模板 B", "score": 0.84}]}
        return _rpc_result(request_id, _tool_content(json.dumps(result, ensure_ascii=False)))
    if name == "get_runtime_status":
        runtime_id = str(arguments.get("runtime_id", ""))
        return _rpc_result(
            request_id,
            _tool_content(json.dumps({"runtime_id": runtime_id, "status": "online"})),
        )
    if name == "create_ticket":
        ticket_id = f"T-{uuid.uuid4().hex[:6]}"
        app.state.tickets[ticket_id] = {
            "id": ticket_id, "title": arguments.get("title", ""), "status": "open"
        }
        return _rpc_result(request_id, _tool_content(json.dumps({"ticket_id": ticket_id})))
    if name == "delete_ticket":
        ticket_id = str(arguments.get("ticket_id", ""))
        existed = app.state.tickets.pop(ticket_id, None) is not None
        return _rpc_result(request_id, _tool_content(json.dumps({"deleted": existed})))
    return _rpc_result(request_id, _tool_content("unreachable", is_error=True))


def _tool_content(text: str, *, is_error: bool = False, error_code: str | None = None) -> dict:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if error_code:
        result["structuredContent"] = {"error_code": error_code}
    return result


def _rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
