"""B-01 / B-02 / B-03 修复前后真实 HTTP 复现探针。

用法：
    python probe_fix_evidence.py --root <repo> --label before

对被测仓库 ``--root`` 起真实 uvicorn 服务（Console / Runtime / Node），用 httpx
走真实 TCP 请求，逐项打印状态码与错误码，不做断言 —— 便于对同一脚本在
「修复前 commit」与「修复后工作树」各跑一次做对照。

注意：修复前的 B-01 会让请求以「连接被重置」结束（异常穿透 BaseHTTPMiddleware，
uvicorn 直接断开连接），因此每次测量都用独立连接，并在服务不可用时重启。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx
import uvicorn


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, app_factory: Callable[[], Any]) -> None:
        self.app_factory = app_factory
        self.port = free_port()
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(self.app_factory(), host="127.0.0.1", port=self.port,
                           log_level="critical")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 20
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=10)
        self.server = None
        self.thread = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def alive(self) -> bool:
        try:
            with httpx.Client(timeout=3) as client:
                return client.get(f"{self.url}/health").status_code < 500
        except httpx.HTTPError:
            return False


def request(server: Server, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """发一次真实请求；连接被重置/超时也照实记录（修复前就是这种表现）。"""
    for attempt in range(2):
        try:
            with httpx.Client(base_url=server.url, timeout=20) as client:
                response = client.request(method, path, **kwargs)
                return {
                    "status": response.status_code,
                    "body": response.text[:220],
                }
        except httpx.HTTPError as exc:
            if attempt == 0 and not server.alive():
                server.stop()
                server.start()
                continue
            return {"transport_error": f"{type(exc).__name__}: {exc}"}
    return {"transport_error": "unreachable"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--label", default="run")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))

    from alembic import command
    from alembic.config import Config

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.db.models import (Node, Role, Runtime, RuntimeGroup, RuntimeGroupMember,
                                   User, UserRole)
    from console.main import create_app
    from console.security.passwords import hash_password
    from node.backends import NoopBackend
    from node.service import create_app as create_node_app
    from node.supervisor import Supervisor, SupervisorConfig
    from runtime.config_store import RuntimeStateStore
    from runtime.service import create_app as create_runtime_app
    from shared.protocols.roles import RoleCode

    report: dict[str, Any] = {"label": args.label, "root": str(root)}

    workdir = Path(tempfile.mkdtemp(prefix=f"fa-probe-{args.label}-"))
    db_path = workdir / "console.db"
    url = f"sqlite:///{db_path}"
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    admin_password = "AdminPassw0rd!2026"
    (workdir / "backups").mkdir(parents=True, exist_ok=True)
    settings = Settings(
        env="probe",
        database_url=url,
        backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins="http://localhost:5173",
        login_rate_limit_window=60,
        login_rate_limit_max=5,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=admin_password,
    )
    console_app = create_app(settings)

    with console_app.state.session_factory() as db:
        bootstrap(db, admin_username="admin", admin_password=admin_password)
        db.flush()
        for name in ("node-a", "node-b"):
            db.add(Node(id=name, name=name, host_label="", status="online", version="",
                        protocol_version="", capabilities_json="[]",
                        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z"))
        db.flush()
        db.add(Runtime(id="runtime-a", node_id="node-a", name="runtime-a", status="online",
                       runtime_version="", protocol_version="", capabilities_json="[]",
                       created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z"))
        db.add(Runtime(id="runtime-b", node_id="node-b", name="runtime-b", status="online",
                       runtime_version="", protocol_version="", capabilities_json="[]",
                       created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z"))
        db.add(RuntimeGroup(id="g-a", name="group-a", description="",
                            created_at="2026-01-01T00:00:00Z"))
        db.add(RuntimeGroupMember(group_id="g-a", runtime_id="runtime-a"))
        viewer_role = db.query(Role).filter(Role.code == RoleCode.VIEWER.value).one()
        db.add(User(id="scoped-1", username="scoped", display_name="scoped",
                    password_hash=hash_password("ScopedPassw0rd!1"), status="active",
                    created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z"))
        db.flush()
        db.add(UserRole(user_id="scoped-1", role_id=viewer_role.id,
                        scope_type="runtime", scope_id="runtime-a"))
        db.commit()

    origin = "http://localhost:5173"
    console = Server(lambda: create_app(settings))
    console.start()
    try:
        # --- B-01 ---
        report["b01_unknown_user"] = request(
            console, "POST", "/api/v1/auth/login",
            json={"username": "ghost-no-such-user", "password": "WhateverPassw0rd!1"},
            headers={"Origin": origin},
        )

        # --- B-02 ---
        scoped_login = request(
            console, "POST", "/api/v1/auth/login",
            json={"username": "scoped", "password": "ScopedPassw0rd!1"},
            headers={"Origin": origin},
        )
        report["b02_login"] = {"status": scoped_login.get("status")}

        cookies = _login_cookies(console, "scoped", "ScopedPassw0rd!1", origin)
        nodes = _with_cookies(console, "GET", "/api/v1/nodes", cookies)
        detail_a = _with_cookies(console, "GET", "/api/v1/nodes/node-a", cookies)
        detail_b = _with_cookies(console, "GET", "/api/v1/nodes/node-b", cookies)
        runtimes = _with_cookies(console, "GET", "/api/v1/runtimes", cookies)
        report["b02_scope"] = {
            "list_nodes_status": nodes.get("status"),
            "list_node_names": _node_names(nodes),
            "detail_node_a": detail_a.get("status"),
            "detail_node_b": detail_b.get("status"),
            "detail_node_b_code": _error_code(detail_b),
            "list_runtime_names": _runtime_names(runtimes),
        }
    finally:
        console.stop()

    # --- B-03：Runtime ---
    os.environ.pop("FA_RUNTIME_INTERNAL_TOKEN", None)
    os.environ.pop("FA_ALLOW_INSECURE_INTERNAL", None)
    runtime_dir = workdir / "runtime"
    runtime_server = Server(
        lambda: create_runtime_app(store=RuntimeStateStore(runtime_dir), client=None,
                                   state_dir=str(runtime_dir))
    )
    runtime_server.start()
    try:
        report["b03_runtime"] = {
            "execute": request(runtime_server, "POST", "/v1/execute",
                               json={"messages": [{"role": "user", "content": "ping"}]}),
            "drain": request(runtime_server, "POST", "/v1/drain", json={"resume": False}),
        }
    finally:
        runtime_server.stop()

    # --- B-03：Node ---
    os.environ.pop("FA_NODE_ACTION_TOKEN", None)
    os.environ.pop("FA_NODE_VERIFY_LABELS", None)
    supervisor = Supervisor(
        SupervisorConfig(node_id="node-a", container="flash-agent-runtime",
                         health_url="http://127.0.0.1:1/health"),
        NoopBackend(),
    )
    node_server = Server(lambda: create_node_app(supervisor=supervisor, client=None))
    node_server.start()
    try:
        action = request(node_server, "POST", "/actions/restart")
        report["b03_node"] = {
            "action": action,
            "backend_calls": [call[0] for call in supervisor.backend.calls],
        }
    finally:
        node_server.stop()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _login_cookies(server: Server, username: str, password: str, origin: str) -> dict[str, str]:
    with httpx.Client(base_url=server.url, timeout=20) as client:
        response = client.post("/api/v1/auth/login",
                               json={"username": username, "password": password},
                               headers={"Origin": origin})
        return {cookie.name: cookie.value for cookie in response.cookies.jar}


def _with_cookies(server: Server, method: str, path: str, cookies: dict[str, str]) -> dict[str, Any]:
    try:
        with httpx.Client(base_url=server.url, timeout=20, cookies=cookies) as client:
            response = client.request(method, path)
            text = response.text
            return {
                "status": response.status_code,
                "body": text[:8000],
                "body_preview": text[:200],
            }
    except httpx.HTTPError as exc:
        return {"transport_error": f"{type(exc).__name__}: {exc}"}


def _json_body(result: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(result.get("body") or "{}")
    except json.JSONDecodeError:
        return {}


def _node_names(result: dict[str, Any]) -> list[str]:
    body = _json_body(result)
    items = body.get("items") or body.get("data", {}).get("items") or []
    return [item.get("name") for item in items]


def _runtime_names(result: dict[str, Any]) -> list[str]:
    body = _json_body(result)
    items = body.get("items") or body.get("data", {}).get("items") or []
    return [item.get("name") for item in items]


def _error_code(result: dict[str, Any]) -> str | None:
    body = _json_body(result)
    return (body.get("error") or {}).get("code")


if __name__ == "__main__":
    raise SystemExit(main())
