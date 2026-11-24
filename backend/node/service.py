"""Node Supervisor HTTP 服务（C-01 容器进程）。

- `GET /health`、`GET /ready`：容器健康检查；
- `GET /actions`：白名单动作；
- `POST /actions/{action}`：执行白名单动作（restart/start/stop/health/reconcile），
  配置了 `FA_NODE_ACTION_TOKEN` 时必须携带 `X-Node-Token`；
- lifespan 中按环境变量启动 WSS 管理客户端（Node 主动连接 Console，C-02/C-03）。

安全：动作白名单 + 禁止参数透传 + 容器归属 Label 校验（见 node/ownership.py）。
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

from node.backends import BackendUnavailable, resolve_backend
from node.control_client import NodeClientConfig, NodeControlClient
from node.ownership import ensure_container_owned
from node.supervisor import ALLOWED_ACTIONS, CommandRejected, Supervisor, SupervisorConfig
from shared.protocols.internal_auth import check_internal_token


def _action_token() -> str:
    return os.environ.get("FA_NODE_ACTION_TOKEN", "")


def _require_action_token(presented: str | None) -> None:
    """B-03：动作口 fail-closed —— 口令缺失默认拒绝，不再短路校验。"""
    allowed, reason = check_internal_token(_action_token(), presented)
    if not allowed:
        raise HTTPException(
            status_code=401, detail=reason, headers={"WWW-Authenticate": "NodeToken"}
        )


def _verify_labels_enabled() -> bool:
    return os.environ.get("FA_NODE_VERIFY_LABELS", "1").strip().lower() not in {"0", "false", "no"}


def _expected_runtime_id() -> str | None:
    """本 Node 应管理的 Runtime id；未配置时只校验 managed + node_id。"""
    return os.environ.get("FA_NODE_RUNTIME_ID") or None


async def _verify_action_ownership(supervisor: Supervisor) -> None:
    """M-10：``/actions/{action}`` 是 WSS 之外的旁路，必须复用同一套归属校验。

    WSS 路径（``node/control_client.py``）在下发动作前校验 Docker Label；HTTP 旁路
    此前直接调 ``supervisor.execute``，等于绕过了归属校验。这里补齐，并且
    「后端不支持 inspect」时 fail-closed（不能校验就不执行）。

    后端故障的错误面收敛在 ``node/ownership.py::ensure_container_owned`` 里统一处理：
    容器不存在（inspect 404）→ ``CommandRejected`` → 400 ``COMMAND_REJECTED``；
    连接/TLS/其它非 2xx → ``BackendUnavailable`` → 503 ``BACKEND_UNAVAILABLE``。
    不再让 ``httpx`` 异常漏成 HTTP 500。
    """
    if not _verify_labels_enabled():
        return
    await ensure_container_owned(
        supervisor.backend,
        supervisor.config.container,
        node_id=supervisor.config.node_id or "",
        runtime_id=_expected_runtime_id(),
        unsupported_message="容器后端不支持归属 Label 校验，拒绝执行旁路动作",
    )


def _control_enabled() -> bool:
    explicit = os.environ.get("FA_CONTROL_ENABLED")
    if explicit is not None:
        return explicit not in {"0", "false", "False", ""}
    if not os.environ.get("FA_CONSOLE_URL"):
        return False
    if os.environ.get("FA_NODE_ENROLLMENT_TOKEN"):
        return True
    from pathlib import Path

    state_dir = os.environ.get("FA_NODE_STATE_DIR", "./var/node")
    return (Path(state_dir) / "credential.json").exists()


def create_app(
    *,
    supervisor: Supervisor | None = None,
    client: NodeControlClient | None = None,
    backend=None,
) -> FastAPI:
    node_supervisor = supervisor or Supervisor(
        SupervisorConfig.from_env(), backend or resolve_backend()
    )
    node_client = client
    if node_client is None and _control_enabled():
        node_client = NodeControlClient(NodeClientConfig.from_env(), supervisor=node_supervisor)

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN001, ANN202
        task = None
        if node_client is not None:
            task = asyncio.create_task(node_client.run_forever(), name="node-control")
        app.state.control_task = task
        try:
            yield
        finally:
            if node_client is not None:
                await node_client.stop()
            if task is not None:
                task.cancel()
                try:
                    await task
                except (Exception, BaseException):  # noqa: BLE001
                    pass

    app = FastAPI(title="FlashAgent Node Supervisor", version="0.1.0", lifespan=lifespan)
    app.state.supervisor = node_supervisor
    app.state.control_client = node_client

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "component": "node",
            "node_id": node_supervisor.config.node_id,
            "control_connected": bool(node_client and node_client.connected),
        }

    @app.get("/ready")
    def ready() -> dict:
        return {
            "status": "ok",
            "action_whitelist": sorted(ALLOWED_ACTIONS),
            "runtime_container": node_supervisor.config.container,
            "control_enabled": node_client is not None,
        }

    @app.get("/actions")
    def actions() -> dict:
        return {"allowed": sorted(ALLOWED_ACTIONS)}

    @app.post("/actions/{action}")
    async def run_action(action: str, x_node_token: str | None = Header(default=None)):
        _require_action_token(x_node_token)
        try:
            await _verify_action_ownership(app.state.supervisor)
            result = await app.state.supervisor.execute(action)
        except CommandRejected as exc:
            return JSONResponse(status_code=400, content={"error": {
                "code": "COMMAND_REJECTED", "message": str(exc)}})
        except BackendUnavailable as exc:
            return JSONResponse(status_code=503, content={"error": {
                "code": "BACKEND_UNAVAILABLE", "message": str(exc)}})
        payload = result.as_dict()
        if not result.ok and result.error == "health_check_failed":
            return JSONResponse(status_code=502, content=payload)
        return payload

    return app


app = create_app()
