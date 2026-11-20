"""审查自建探针用上游桩：模拟 OpenAI 兼容 /v1/models 的各种上游行为。

路径约定：<scenario>/v1/models
- ok        : 200 + 2 个模型（含重复/空 id/非 dict 脏条目）
- auth      : 无 Authorization → 401；有 → 200
- forbidden : 403
- err500    : 500
- notjson   : 200 + text/plain "hello"
- empty     : 200 + {"data": []}
- slow      : sleep 5s 后 200
- redirect  : 302 → /ok/v1/models
- big       : 200 + 1.2MB 响应体
- echo      : 200 + data 里回显收到的 Authorization 头（用于验证 Bearer 语义）
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse

app = FastAPI()


def models(*ids: str) -> JSONResponse:
    return JSONResponse({"object": "list", "data": [{"id": i, "owned_by": "stub"} for i in ids]})


@app.get("/{scenario}/v1/models")
async def get_models(scenario: str, request: Request):
    auth = request.headers.get("authorization")
    if scenario == "ok":
        return models("alpha", "beta")
    if scenario == "auth":
        if not auth:
            return JSONResponse({"error": {"message": "missing key"}}, status_code=401)
        return models("alpha", "beta")
    if scenario == "forbidden":
        return JSONResponse({"error": {"message": "no"}}, status_code=403)
    if scenario == "err500":
        return JSONResponse({"error": {"message": "boom"}}, status_code=500)
    if scenario == "notjson":
        return PlainTextResponse("hello, not json")
    if scenario == "empty":
        return JSONResponse({"object": "list", "data": []})
    if scenario == "dirty":
        return JSONResponse(
            {"data": [
                {"id": "dup"}, {"id": "dup"}, {"id": ""}, {"id": 7}, "str",
                {"id": " good "}, {"id": "x", "created": True, "owned_by": 3},
            ]}
        )
    if scenario == "slow":
        await asyncio.sleep(5)
        return models("alpha")
    if scenario == "redirect":
        return RedirectResponse(url="/ok/v1/models", status_code=302)
    if scenario == "big":
        return JSONResponse({"data": [{"id": "a" * 600_000}, {"id": "b" * 600_000}]})
    if scenario == "echo":
        return JSONResponse({"data": [{"id": "auth:" + (auth or "none")}]})
    return JSONResponse({"error": {"message": "unknown scenario"}}, status_code=404)
