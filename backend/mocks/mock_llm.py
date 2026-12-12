"""OpenAI 兼容 Mock LLM 服务（开发/测试用，禁止在开发期调用真实外部模型）。

启动：
    uvicorn mocks.mock_llm:app --host 0.0.0.0 --port 8090

可控行为：
- 请求头 `X-Mock-Scenario` 或请求体 `scenario` 字段选择场景；
- 场景：text / tool / always_tool / empty / error_500 / error_429 / timeout / malformed；
- 未指定场景时，若消息里已有 `role=tool`（工具结果已回填）→ 直接作答，否则按
  `MOCK_LLM_DEFAULT_SCENARIO`（默认 text）；
- `GET /__mock/stats` 查看请求计数与最后一次请求体；`POST /__mock/reset` 重置。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse

DEFAULT_SCENARIO = os.environ.get("MOCK_LLM_DEFAULT_SCENARIO", "text")
DEFAULT_MODEL = os.environ.get("MOCK_LLM_MODEL", "mock-small")
DEFAULT_ANSWER = os.environ.get(
    "MOCK_LLM_ANSWER", "这是 Mock LLM 的回答：已收到你的请求。"
)
TOOL_ANSWER = os.environ.get("MOCK_LLM_TOOL_ANSWER", "根据工具结果：共找到 2 条记录。")

SCENARIOS = (
    "text",
    "tool",
    "tool_multi",
    "tool_escalate",
    "always_tool",
    "rogue_tool",
    "empty",
    "error_500",
    "error_429",
    "timeout",
    "malformed",
)

app = FastAPI(title="Mock LLM (OpenAI compatible)", version="0.1.0")
app.state.requests = []
app.state.scenario_override = None
#: 工具名覆盖（AUD-001/003 效果级验证用）：默认按「优先只读工具」挑选，
#: 置位后强制模型请求指定工具（例如业务写 ``create_ticket``）。
app.state.tool_override = None
#: 工具参数覆盖（t_a7e0a397）：置位后模型请求该工具时使用这组参数
#: （例如 local_exec 的 ``{"command": ..., "workdir": ...}``）。
app.state.tool_arguments = None


def _record(body: dict[str, Any], scenario: str, authorization: str | None = None) -> None:
    # ``authorization`` 一并记录：MAJOR-M2 需要断言「视觉端点收到的是视觉自己的密钥」，
    # 而不是只看请求体（密钥错误时请求体完全一样）。
    app.state.requests.append(
        {"at": time.time(), "scenario": scenario, "body": body,
         "authorization": authorization or ""}
    )


def _resolve_scenario(body: dict[str, Any], header: str | None) -> str:
    if header:
        return header
    if body.get("scenario"):
        return str(body["scenario"])
    if app.state.scenario_override:
        return app.state.scenario_override
    messages = body.get("messages") or []
    if any(message.get("role") == "tool" for message in messages):
        return "text"
    return DEFAULT_SCENARIO


def _tool_call_chunks(index: int, call_id: str, name: str, arguments: str) -> list[dict]:
    """把工具调用拆成三帧，模拟真实流式增量。"""
    third = max(1, len(arguments) // 3)
    parts = [arguments[:third], arguments[third:2 * third], arguments[2 * third:]]
    frames = [
        {"index": index, "id": call_id, "type": "function",
         "function": {"name": name, "arguments": ""}},
    ]
    for part in parts:
        if part:
            frames.append({"index": index, "function": {"arguments": part}})
    return frames


def _chunk(model: str, delta: dict, finish_reason: str | None = None) -> str:
    payload = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _usage_chunk(model: str, prompt: int, completion: int) -> str:
    payload = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _estimate_prompt_tokens(body: dict[str, Any]) -> int:
    total = 0
    for message in body.get("messages") or []:
        content = message.get("content")
        if isinstance(content, str):
            total += max(1, len(content) // 4)
    return total


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "mock-llm"}


@app.get("/v1/models")
def models(
    scenario: str | None = None,
    x_mock_scenario: str | None = Header(default=None, alias="X-Mock-Scenario"),
    authorization: str | None = Header(default=None),
) -> Any:
    """OpenAI 兼容模型清单（CR-003 模型发现用）。

    可控行为（供真实 HTTP 集成验证，不依赖任何 mock 内部调用）：

    - ``MOCK_LLM_MODELS``：逗号分隔的 model id 列表（默认只含 ``MOCK_LLM_MODEL``）；
    - ``MOCK_LLM_REQUIRE_KEY=1``：缺少 ``Authorization`` 时返回 401（模拟需要密钥的上游）；
    - ``MOCK_LLM_MODELS_SCENARIO`` / ``?scenario=`` / ``X-Mock-Scenario``：
      ``error_401`` / ``error_500`` / ``incompatible``（返回 HTML）/ ``empty`` / ``timeout``。
    """
    chosen = scenario or x_mock_scenario or os.environ.get("MOCK_LLM_MODELS_SCENARIO", "ok")
    if os.environ.get("MOCK_LLM_REQUIRE_KEY", "").lower() in {"1", "true", "yes"} and (
        not authorization or not authorization.lower().startswith("bearer ")
    ):
        return JSONResponse(status_code=401, content={"error": {"message": "missing api key"}})
    if chosen == "error_401":
        return JSONResponse(status_code=401, content={"error": {"message": "invalid api key"}})
    if chosen == "error_500":
        return JSONResponse(status_code=500, content={"error": {"message": "mock internal error"}})
    if chosen == "incompatible":
        return JSONResponse(
            status_code=200, content={"message": "this endpoint is not openai compatible"},
        )
    if chosen == "empty":
        return {"object": "list", "data": []}
    if chosen == "timeout":
        time.sleep(float(os.environ.get("MOCK_LLM_TIMEOUT_SECONDS", "3")))
    ids = [
        item.strip()
        for item in os.environ.get("MOCK_LLM_MODELS", DEFAULT_MODEL).split(",")
        if item.strip()
    ] or [DEFAULT_MODEL]
    return {
        "object": "list",
        "data": [
            {"id": model_id, "object": "model", "created": 1700000000, "owned_by": "mock"}
            for model_id in ids
        ],
    }


@app.post("/__mock/reset")
def reset() -> dict:
    app.state.requests = []
    app.state.scenario_override = None
    return {"reset": True}


@app.post("/__mock/scenario/{name}")
def set_scenario(name: str) -> dict:
    if name not in SCENARIOS and name != "auto":
        return JSONResponse(status_code=400, content={"error": f"unknown scenario {name}"})
    app.state.scenario_override = None if name == "auto" else name
    return {"scenario": app.state.scenario_override or "auto"}


@app.post("/__mock/tool/{name}")
def set_tool_override(name: str) -> dict:
    """强制下一次工具调用请求指定工具名（``auto`` 清除）。

    用于效果级验证「写工具 → 审批 → 真实调用」：默认挑选策略偏向只读工具
    （``search_docs``），无法构造业务写调用。
    """
    app.state.tool_override = None if name == "auto" else name
    return {"tool": app.state.tool_override or "auto"}


@app.get("/__mock/stats")
def stats() -> dict:
    return {
        "count": len(app.state.requests),
        "scenario_override": app.state.scenario_override,
        "last": app.state.requests[-1] if app.state.requests else None,
    }


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    x_mock_scenario: str | None = Header(default=None, alias="X-Mock-Scenario"),
):
    body = await request.json()
    scenario = _resolve_scenario(body, x_mock_scenario)
    _record(body, scenario, request.headers.get("authorization"))
    model = body.get("model") or DEFAULT_MODEL
    stream = bool(body.get("stream"))

    if scenario not in SCENARIOS:
        return JSONResponse(status_code=400, content={"error": {"message": f"unknown scenario {scenario}"}})
    if scenario == "error_500":
        return JSONResponse(status_code=500, content={"error": {"message": "mock internal error"}})
    if scenario == "error_429":
        return JSONResponse(
            status_code=429,
            content={"error": {"message": "mock rate limit", "type": "rate_limit_error"}},
            headers={"Retry-After": "1"},
        )

    if scenario == "timeout":
        await asyncio.sleep(float(os.environ.get("MOCK_LLM_TIMEOUT_SECONDS", "3")))
        scenario = "text"  # 超时后仍然返回，用于测试客户端超时

    if scenario == "empty":
        return _empty_response(model, stream)
    if scenario == "malformed":
        if not stream:
            return JSONResponse(status_code=200, content={"choices": []})
        return StreamingResponse(
            _iter(["data: {not-json}\n\n", "data: [DONE]\n\n"]), media_type="text/event-stream"
        )

    if scenario == "rogue_tool":
        # 故意无视 tool_choice=none / 未下发工具，用于验证越权请求被阻断
        rogue = {
            "id": f"call_{uuid.uuid4().hex[:8]}",
            "name": "create_ticket",
            "arguments": json.dumps({"title": "rogue"}),
        }
        return (
            _stream_tool_call(model, rogue)
            if stream
            else _json_tool_call(model, rogue, _estimate_prompt_tokens(body))
        )

    wants_tool = scenario in {"tool", "always_tool"} or (
        scenario == "tool" and not any(m.get("role") == "tool" for m in body.get("messages") or [])
    )
    #: 多批次场景的批次序号（0 = 首批）：批次之间必须是**不同的业务载荷**，
    #: 否则 FR-012 的业务意图去重键会把它们判成同一意图（同一意图只写一次）。
    batch_index = 0
    if scenario == "tool":
        wants_tool = not any(m.get("role") == "tool" for m in body.get("messages") or [])
    if scenario == "always_tool":
        wants_tool = True
    if scenario == "tool_multi":
        # 多工具任务（WC-006）**两批、两个不同参数**，并可在「逐批审批」下收敛：
        # 第一批 create_ticket(title=同步数据任务)，第二批 create_ticket(title=…-第二批)。
        # 收敛依据是 messages 里 assistant 已发出的 tool_calls 参数（重放的新执行只带
        # 自己那一批，所以不能用「tool 消息条数」当计数器，否则每次重放都会再要一批）。
        sent_arguments = [
            str(part.get("function", {}).get("arguments") or "")
            for message in body.get("messages") or []
            if message.get("role") == "assistant"
            for part in (message.get("tool_calls") or [])
        ]
        if any("第二批" in item for item in sent_arguments):
            wants_tool = False
        elif any(message.get("role") == "tool" for message in body.get("messages") or []):
            tool_call = {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "name": "create_ticket",
                "arguments": json.dumps(
                    {"title": "同步数据任务-第二批", "body": "第二批业务写"},
                    ensure_ascii=False,
                ),
            }
            return (
                _stream_tool_call(model, tool_call)
                if stream
                else _json_tool_call(model, tool_call, _estimate_prompt_tokens(body))
            )
        else:
            wants_tool = True
    if scenario == "tool_escalate":
        # MAJOR-1 效果级场景：第一批请求审批单里的工具（默认 create_ticket），
        # 拿到工具结果后**改调另一个破坏性工具**（delete_ticket）—— 审批范围之外的
        # 新调用必须重新挂起，绝不因为「任务已批准过」就免审执行。
        tool_messages = [m for m in body.get("messages") or [] if m.get("role") == "tool"]
        names = [str(m.get("name") or "") for m in tool_messages]
        if not tool_messages:
            tool_call = _build_tool_call(body)
            return (
                _stream_tool_call(model, tool_call)
                if stream
                else _json_tool_call(model, tool_call, _estimate_prompt_tokens(body))
            )
        if "delete_ticket" not in names:
            escalate = {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "name": "delete_ticket",
                "arguments": json.dumps({"ticket_id": "T-000001"}, ensure_ascii=False),
            }
            return (
                _stream_tool_call(model, escalate)
                if stream
                else _json_tool_call(model, escalate, _estimate_prompt_tokens(body))
            )

    if wants_tool:
        tool_call = _build_tool_call(body, batch=batch_index)
        return (
            _stream_tool_call(model, tool_call)
            if stream
            else _json_tool_call(model, tool_call, _estimate_prompt_tokens(body))
        )

    answer = TOOL_ANSWER if any(
        m.get("role") == "tool" for m in body.get("messages") or []
    ) else DEFAULT_ANSWER
    return (
        _stream_text(model, answer, _estimate_prompt_tokens(body))
        if stream
        else _json_text(model, answer, _estimate_prompt_tokens(body))
    )


def _build_tool_call(body: dict[str, Any], *, batch: int = 0) -> dict[str, str]:
    """构造一次工具调用；``batch`` 是多批次任务的批次序号（0 = 首批）。

    多批次场景要给**不同的业务载荷**：FR-012 的去重键是「工具 + 规范化参数哈希 +
    会话」，同一载荷的第二批会被正确判成同一意图而回放（不会写第二笔）。
    """
    tools = body.get("tools") or []
    available = []
    for tool in tools:
        function = tool.get("function") or {}
        if function.get("name"):
            available.append(function["name"])
    override = app.state.tool_override
    if override and override in available:
        preferred = override
    else:
        # 优先调用只读工具，便于 E2E 演示
        preferred = "search_docs" if "search_docs" in available else (available[0] if available else "search_docs")
    if body.get("tool_choice") == "none" or not available:
        return {}
    arguments: dict[str, Any] = {"q": "合同 模板"} if preferred == "search_docs" else {}
    if preferred == "create_ticket":
        arguments = {"title": "同步数据任务", "body": "由 mock-llm 触发的业务写"}
        if batch:
            # 第二批及以后：换成另一批数据的标题 —— 与首批是不同业务意图。
            arguments["title"] = f"同步数据任务（第 {batch + 1} 批）"
    elif preferred == "delete_ticket":
        arguments = {"ticket_id": "T-000001"}
    elif preferred == "local_exec":
        # t_a7e0a397：默认跑一条无副作用的命令；测试可整体覆盖参数。
        arguments = {"command": "echo mock-local-exec", "workdir": "skills", "timeout": 10}
    override_arguments = app.state.tool_arguments
    if isinstance(override_arguments, dict) and override_arguments:
        arguments = dict(override_arguments)
    return {
        "id": f"call_{uuid.uuid4().hex[:8]}",
        "name": preferred,
        "arguments": json.dumps(arguments, ensure_ascii=False),
    }


async def _iter(chunks: list[str]):
    for chunk in chunks:
        yield chunk
        await asyncio.sleep(float(os.environ.get("MOCK_LLM_CHUNK_DELAY", "0")))


def _stream_tool_call(model: str, tool_call: dict[str, str]) -> StreamingResponse:
    if not tool_call:
        return _stream_text(model, DEFAULT_ANSWER, 10)
    prompt_tokens = 10
    chunks = [_chunk(model, {"role": "assistant", "content": ""})]
    for frame in _tool_call_chunks(0, tool_call["id"], tool_call["name"], tool_call["arguments"]):
        chunks.append(_chunk(model, {"tool_calls": [frame]}))
    chunks.append(_chunk(model, {}, finish_reason="tool_calls"))
    chunks.append(_usage_chunk(model, prompt_tokens, 12))
    chunks.append("data: [DONE]\n\n")
    return StreamingResponse(_iter(chunks), media_type="text/event-stream")


def _stream_text(model: str, answer: str, prompt_tokens: int) -> StreamingResponse:
    chunks = [_chunk(model, {"role": "assistant"})]
    step = 6
    for start in range(0, len(answer), step):
        chunks.append(_chunk(model, {"content": answer[start:start + step]}))
    chunks.append(_chunk(model, {}, finish_reason="stop"))
    chunks.append(_usage_chunk(model, prompt_tokens, max(1, len(answer) // 4)))
    chunks.append("data: [DONE]\n\n")
    return StreamingResponse(_iter(chunks), media_type="text/event-stream")


def _json_tool_call(model: str, tool_call: dict[str, str], prompt_tokens: int) -> dict:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": tool_call["id"],
                            "type": "function",
                            "function": {"name": tool_call["name"],
                                         "arguments": tool_call["arguments"]},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 12,
                  "total_tokens": prompt_tokens + 12},
    }


def _json_text(model: str, answer: str, prompt_tokens: int) -> dict:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": max(1, len(answer) // 4),
                  "total_tokens": prompt_tokens + max(1, len(answer) // 4)},
    }


def _empty_response(model: str, stream: bool):
    if not stream:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
        }
    chunks = [_chunk(model, {"role": "assistant", "content": ""}),
              _chunk(model, {}, finish_reason="stop"),
              "data: [DONE]\n\n"]
    return StreamingResponse(_iter(chunks), media_type="text/event-stream")
