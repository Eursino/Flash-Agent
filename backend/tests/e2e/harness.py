"""E2E harness：真实 Uvicorn/WebSocket/HTTP，全 Mock 外部依赖。

组件：
- ConsoleHarness：真实 Console ASGI 服务（uvicorn）+ SQLite（Alembic 迁移）；
- MockServices：Mock LLM 与 Mock MCP 两个真实 HTTP 服务；
- RuntimeContainer：模拟 Docker 中的 Runtime 进程（独立状态目录 + 控制客户端 + HTTP）；
- ContainerBackend：Node 的容器执行后端（stop/start/inspect Labels）；
- NodeHarness：真实 Node 管理客户端（WSS 连接 Console）。

Node 的 stop/start 真的会终止并重启 Runtime 的 HTTP 服务与控制客户端；Runtime 的
配置与 Session 位于同一个持久化状态目录，因此重启后仍保留（对应容器卷语义）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from alembic import command
from alembic.config import Config as AlembicConfig

from node.control_client import NodeClientConfig, NodeControlClient
from node.ownership import expected_labels
from node.supervisor import Supervisor, SupervisorConfig
from runtime.config_store import RuntimeStateStore
from runtime.control_client import RuntimeClientConfig, RuntimeControlClient
from runtime.service import create_app as create_runtime_app

ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://localhost:5173"
# B-03：Runtime 管理口已改为 fail-closed，E2E 必须带上与进程环境一致的口令
E2E_RUNTIME_TOKEN = "e2e-runtime-internal-token"
ADMIN_PASSWORD = "E2eAdminPassw0rd!2026"
RUNTIME_NAME = "合同助手01"
NODE_NAME = "node-e2e-1"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_until(predicate, *, timeout: float = 30.0, interval: float = 0.1,
                     description: str = "") -> Any:
    """轮询直到 predicate 返回真值；返回该值。"""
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
    raise TimeoutError(f"等待超时（{description}），最后值={last!r}")


class _ShutdownNoiseFilter(logging.Filter):
    """N-09：过滤关闭阶段正常的 ``CancelledError`` traceback。

    Starlette 的 lifespan 在进程退出时会把 ``asyncio.CancelledError`` 打成 ERROR + 完整
    traceback（每次 E2E 约 7 条），会掩盖真实错误。这里只丢弃 ``exc_info`` 是
    CancelledError 的记录，其它错误照常输出。
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D102
        if record.exc_info and isinstance(record.exc_info[1], asyncio.CancelledError):
            return False
        # uvicorn 的 lifespan 关闭分支把 traceback 直接拼进 message（exc_info 为空），
        # 这里按文本特征丢弃「关闭阶段 lifespan CancelledError」，其余错误照常输出。
        message = record.getMessage()
        if "CancelledError" in message and "lifespan" in message:
            return False
        return True


_NOISE_FILTER_INSTALLED = False


def _install_shutdown_noise_filter() -> None:
    """幂等安装：uvicorn 启动时用 dictConfig 重建 logger，会丢掉之前的 filter，
    因此本函数在 ``start``/``stop`` 时都会再检查一次。"""
    global _NOISE_FILTER_INSTALLED
    for name in ("uvicorn.error", "uvicorn.access", "asyncio"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, _ShutdownNoiseFilter) for item in logger.filters):
            logger.addFilter(_ShutdownNoiseFilter())
    _NOISE_FILTER_INSTALLED = True


class UvicornServer:
    def __init__(self, app, port: int) -> None:
        _install_shutdown_noise_filter()
        self.app = app
        self.port = port
        self.server: uvicorn.Server | None = None
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning",
            lifespan="on", ws="websockets", access_log=False,
        )
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve(), name=f"uvicorn-{self.port}")
        await wait_until(lambda: self.server.started, timeout=20, description="uvicorn 启动")
        # uvicorn 在 serve() 里用 dictConfig 重建 logger，启动后补装关闭噪声过滤器。
        _install_shutdown_noise_filter()

    async def stop(self) -> None:
        _install_shutdown_noise_filter()
        if self.server is not None:
            self.server.should_exit = True
            self.server.force_exit = True
        if self.task is not None:
            try:
                await asyncio.wait_for(self.task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self.task.cancel()
        self.server = None
        self.task = None


class ConsoleHarness:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.db_path = root / "console.db"
        self.schema = "t_e2e_" + os.urandom(6).hex()
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.app = None
        self.server: UvicornServer | None = None
        self.http: httpx.AsyncClient | None = None
        self.csrf = ""
        self.start_count = 0

    @property
    def database_url(self) -> str:
        """v1.1 W4-6：SQLite 退役，E2E Console 用 PostgreSQL 隔离 schema。"""
        from tests.conftest import PG_ADMIN_URL, pg_url_for_schema

        if not PG_ADMIN_URL:
            raise RuntimeError("E2E harness 需要 FA_TEST_PG_URL（v1.1 SQLite 已退役）")
        return pg_url_for_schema(self.schema)

    def _drop_schema(self) -> None:
        from sqlalchemy import create_engine

        from tests.conftest import PG_ADMIN_URL

        if not PG_ADMIN_URL or not self.schema:
            return
        engine = create_engine(PG_ADMIN_URL)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        finally:
            engine.dispose()

    def migrate(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        from console.db.alembic_url import set_alembic_url

        cfg = AlembicConfig(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
        # W4-3c（W4-3b R1 A-3）：与主入口/conftest 共用同一份 ``%``→``%%`` 转义。
        # 本 harness 的 URL 恒带 ``options=-csearch_path%3D<schema>``，未转义时
        # ``command.upgrade`` 抛 ``ValueError: invalid interpolation syntax`` 且回显口令。
        set_alembic_url(cfg, self.database_url)
        command.upgrade(cfg, "head")

    def build_app(self):
        from console.config import Settings
        from console.db.bootstrap import bootstrap
        from console.main import create_app

        settings = Settings(
            env="test",
            database_url=self.database_url,
            backup_dir=str(self.root / "backups"),
            session_secret="e2e-secret-key-with-at-least-32-characters",
            cookie_secure=False,
            allowed_origins=ORIGIN,
            login_rate_limit_window=60,
            login_rate_limit_max=100,
            control_enabled=True,
            control_heartbeat_interval_seconds=0.3,
            control_offline_threshold_seconds=2.0,
            control_tick_interval_seconds=0.08,
            control_command_ttl_seconds=8,
            control_max_attempts=2,
            control_message_retention_seconds=600,
            metrics_bucket_seconds=60,
        )
        app = create_app(settings)
        with app.state.session_factory() as session:
            bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
            session.commit()
        self.app = app
        return app

    async def start(self) -> None:
        if self.app is None:
            self.build_app()
        self.server = UvicornServer(self.app, self.port)
        await self.server.start()
        self.start_count += 1
        if self.http is None:
            self.http = httpx.AsyncClient(base_url=self.base_url, timeout=20.0)

        async def healthy() -> bool:
            try:
                response = await self.http.get("/health")
                return response.status_code == 200
            except httpx.HTTPError:
                return False

        await wait_until(healthy, timeout=15, description="console health")

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.stop()
        self.server = None

    async def aclose(self) -> None:
        await self.stop()
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    # --- HTTP 便捷方法 ---
    async def login(self) -> None:
        assert self.http is not None
        response = await self.http.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 200, response.text
        self.csrf = response.json()["data"]["csrf_token"]

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "X-CSRF-Token": self.csrf}

    async def get(self, path: str, **kwargs) -> Any:
        assert self.http is not None
        response = await self.http.get(path, headers={"Origin": ORIGIN}, **kwargs)
        return response

    async def post(self, path: str, json_body: dict | None = None,
                   headers: dict | None = None) -> httpx.Response:
        assert self.http is not None
        merged = {**self.auth_headers, **(headers or {})}
        return await self.http.post(path, json=json_body or {}, headers=merged)


class MockServices:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.llm_port = free_port()
        self.mcp_port = free_port()
        self.llm_url = f"http://127.0.0.1:{self.llm_port}"
        self.mcp_url = f"http://127.0.0.1:{self.mcp_port}"
        self._servers: list[UvicornServer] = []

    async def start(self) -> None:
        from mocks.mock_llm import app as llm_app
        from mocks.mock_mcp import app as mcp_app

        for app, port in ((llm_app, self.llm_port), (mcp_app, self.mcp_port)):
            server = UvicornServer(app, port)
            await server.start()
            self._servers.append(server)

        async def healthy() -> bool:
            try:
                response = await asyncio.to_thread(
                    httpx.get, f"{self.llm_url}/health", timeout=2
                )
                return response.status_code == 200
            except httpx.HTTPError:
                return False

        await wait_until(healthy, timeout=10, description="mock llm")

    async def stop(self) -> None:
        for server in self._servers:
            await server.stop()
        self._servers.clear()

    async def set_llm_scenario(self, name: str) -> None:
        await asyncio.to_thread(
            httpx.post, f"{self.llm_url}/__mock/scenario/{name}", timeout=5
        )

    async def llm_stats(self) -> dict[str, Any]:
        response = await asyncio.to_thread(
            httpx.get, f"{self.llm_url}/__mock/stats", timeout=5
        )
        return response.json()

    def mcp_calls(self) -> list[dict[str, Any]]:
        from mocks.mock_mcp import app as mcp_app

        return list(mcp_app.state.calls)


class RuntimeContainer:
    """模拟 Docker 中的 Runtime 容器（含持久化卷 state_dir）。"""

    def __init__(
        self,
        *,
        state_dir: Path,
        console_url: str,
        runtime_name: str,
        node_id: str,
        runtime_id: str,
        enrollment_token: str,
        mcp_url: str,
        port: int,
    ) -> None:
        self.state_dir = state_dir
        self.console_url = console_url
        self.runtime_name = runtime_name
        self.node_id = node_id
        self.runtime_id = runtime_id
        self.enrollment_token = enrollment_token
        self.mcp_url = mcp_url
        self.port = port
        self.server: UvicornServer | None = None
        self.client: RuntimeControlClient | None = None
        self.store: RuntimeStateStore | None = None
        self.start_count = 0
        self.stop_count = 0

    @property
    def health_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/health"

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("FA_RUNTIME_INTERNAL_TOKEN", E2E_RUNTIME_TOKEN)
        # DEF-003：E2E 没有真实的 Provider 端点（配置里的 provider 是 compose 服务名），
        # 显式关闭 last_good 提升前的主动探测；探测逻辑由 test_def003_last_good_probe 取证。
        os.environ.setdefault("FA_LAST_GOOD_PROBE", "0")
        self.store = RuntimeStateStore(self.state_dir)
        config = RuntimeClientConfig(
            console_url=self.console_url,
            enrollment_token=self.enrollment_token,
            runtime_name=self.runtime_name,
            node_id=self.node_id,
            state_dir=str(self.state_dir),
            heartbeat_interval_seconds=0.3,
            telemetry_interval_seconds=0.5,
            reconnect_base_seconds=0.2,
            reconnect_max_seconds=2.0,
            mcp_url=self.mcp_url,
            # M-06：E2E 把健康观察窗口压到 3s，便于验证「应用瞬间不推进 last_good，
            # 窗口通过后才推进」的两段行为（生产默认 30s）。
            health_observation_seconds=3.0,
        )
        self.client = RuntimeControlClient(config, store=self.store)
        app = create_runtime_app(store=self.store, client=self.client,
                                 state_dir=str(self.state_dir))
        self.server = UvicornServer(app, self.port)
        await self.server.start()
        self.start_count += 1

        async def healthy() -> bool:
            try:
                async with httpx.AsyncClient(timeout=2) as client:
                    response = await client.get(self.health_url)
                    return response.status_code == 200
            except httpx.HTTPError:
                return False

        await wait_until(healthy, timeout=15, description="runtime health")

    async def stop(self) -> None:
        self.stop_count += 1
        if self.client is not None:
            await self.client.stop()
        if self.server is not None:
            await self.server.stop()
        self.server = None
        self.client = None

    async def inspect(self, container: str) -> dict[str, Any]:
        return {
            "Name": container,
            "Config": {"Labels": expected_labels(self.node_id, self.runtime_id)},
        }

    async def execute(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"{self.http_url}/v1/execute", json=payload,
                headers={"X-Runtime-Token": os.environ.get("FA_RUNTIME_INTERNAL_TOKEN", "")},
            )
            response.raise_for_status()
            return response.json()

    async def config_view(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(f"{self.http_url}/v1/config")
            response.raise_for_status()
            return response.json()

    async def session(self, key: str) -> dict[str, Any] | None:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(f"{self.http_url}/v1/sessions/{key}")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()


class RuntimeContainerBackend:
    """Node 的容器执行后端：真实 stop/start Runtime 进程，inspect 返回归属 Labels。"""

    def __init__(self, container: "RuntimeContainer") -> None:
        self.container = container
        self.calls: list[str] = []

    async def stop(self, name: str) -> None:
        self.calls.append("stop")
        await self.container.stop()

    async def start(self, name: str) -> None:
        self.calls.append("start")
        await self.container.start()

    async def inspect(self, name: str) -> dict[str, Any]:
        return await self.container.inspect(name)


class NodeHarness:
    def __init__(
        self,
        *,
        state_dir: Path,
        console_url: str,
        node_name: str,
        enrollment_token: str,
        container: RuntimeContainer,
    ) -> None:
        self.state_dir = state_dir
        self.console_url = console_url
        self.node_name = node_name
        self.enrollment_token = enrollment_token
        self.container = container
        self.backend = RuntimeContainerBackend(container)
        self.supervisor = Supervisor(
            SupervisorConfig(
                node_id=node_name,
                container="flash-agent-runtime",
                health_url=container.health_url,
                drain_seconds=0,
                stop_timeout_seconds=10,
                start_timeout_seconds=15,
                health_timeout_seconds=15,
                health_poll_interval=0.2,
            ),
            self.backend,
        )
        self.client = NodeControlClient(
            NodeClientConfig(
                console_url=console_url,
                enrollment_token=enrollment_token,
                node_name=node_name,
                state_dir=str(state_dir),
                heartbeat_interval_seconds=0.3,
                reconnect_base_seconds=0.2,
                reconnect_max_seconds=2.0,
                allowed_runtime_ids={container.runtime_id},
                verify_labels=True,
            ),
            supervisor=self.supervisor,
            backend=self.backend,
        )
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.task = asyncio.create_task(self.client.run_forever(), name="e2e-node")

    async def stop(self) -> None:
        await self.client.stop()
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (Exception, BaseException):  # noqa: BLE001
                pass
            self.task = None


@dataclass
class Evidence:
    started_at: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)

    def step(self, name: str, status: str, detail: dict[str, Any] | None = None) -> None:
        self.steps.append(
            {
                "step": name,
                "status": status,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "detail": detail or {},
            }
        )

    def check(self, name: str, passed: bool, detail: Any = None) -> None:
        self.checks.append({"check": name, "passed": bool(passed), "detail": detail})

    @property
    def passed(self) -> bool:
        return all(check["passed"] for check in self.checks) and bool(self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "passed": self.passed,
            "steps": self.steps,
            "checks": self.checks,
            "artifacts": self.artifacts,
        }


def dump_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
