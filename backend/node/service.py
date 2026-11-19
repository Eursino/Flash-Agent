"""Node Supervisor HTTP 服务（C-01 容器进程）。

与 Console 的完整 WSS 通道在 M2 实现；本阶段提供：
- `GET /health`、`GET /ready`：容器健康检查；
- `GET /actions`：白名单动作；
- `POST /actions/{action}`：执行白名单动作（restart/start/stop/health/reconcile）。

安全：动作白名单 + 禁止参数透传（见 node/supervisor.py）。
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from node.backends import BackendUnavailable, resolve_backend
from node.supervisor import ALLOWED_ACTIONS, CommandRejected, Supervisor, SupervisorConfig

app = FastAPI(title="FlashAgent Node Supervisor", version="0.1.0")
app.state.supervisor = Supervisor(SupervisorConfig.from_env(), resolve_backend())


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "component": "node", "node_id": app.state.supervisor.config.node_id}


@app.get("/ready")
def ready() -> dict:
    return {
        "status": "ok",
        "action_whitelist": sorted(ALLOWED_ACTIONS),
        "runtime_container": app.state.supervisor.config.container,
    }


@app.get("/actions")
def actions() -> dict:
    return {"allowed": sorted(ALLOWED_ACTIONS)}


@app.post("/actions/{action}")
async def run_action(action: str):
    try:
        result = await app.state.supervisor.execute(action)
    except CommandRejected as exc:
        return JSONResponse(status_code=400, content={"error": {"code": "COMMAND_REJECTED",
                                                               "message": str(exc)}})
    except BackendUnavailable as exc:
        return JSONResponse(status_code=503, content={"error": {"code": "BACKEND_UNAVAILABLE",
                                                               "message": str(exc)}})
    payload = result.as_dict()
    if not result.ok and result.error == "health_check_failed":
        return JSONResponse(status_code=502, content=payload)
    return payload
