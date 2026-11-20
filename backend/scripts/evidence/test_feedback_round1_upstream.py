"""CR-003 上游错误分类的真实 HTTP 证据（真实 Mock LLM 进程 + 真实 Console 进程）。

覆盖：无密钥被上游 401 / 有短密钥成功 / 非兼容响应 / 读超时。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "EvidencePassw0rd!2026"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_http(url: str, timeout: float = 20.0) -> None:
    import httpx

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(url)
                if response.status_code < 500:
                    return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    raise RuntimeError(f"service not ready: {url}")


def start_mock(env_extra: dict[str, str]) -> tuple[subprocess.Popen, int]:
    port = free_port()
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(ROOT))
    env.update(env_extra)
    proc = subprocess.Popen(
        [str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn", "mocks.mock_llm:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env,
    )
    return proc, port


def stop_mock(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


async def main() -> int:
    import httpx
    import uvicorn
    from alembic import command
    from alembic.config import Config as AlembicConfig

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    os.environ["FA_MASTER_KEY"] = "evidence-master-key-with-32-characters!!"
    scratch = Path("/opt/data/profiles/backend_dev/cache/scratch/evidence/upstream")
    scratch.mkdir(parents=True, exist_ok=True)
    db_path = scratch / "console.db"
    if db_path.exists():
        db_path.unlink()

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")
    app = create_app(Settings(
        env="test", database_url=f"sqlite:///{db_path}",
        backup_dir=str(scratch / "backups"),
        session_secret="evidence-secret-key-with-at-least-32-chars",
        cookie_secure=False, allowed_origins=ORIGIN,
        login_rate_limit_window=60, login_rate_limit_max=100,
        control_enabled=False,
    ))
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    console_port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=console_port, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    evidence: dict[str, object] = {}
    mock: subprocess.Popen | None = None
    try:
        await wait_http(f"http://127.0.0.1:{console_port}/health")
        async with httpx.AsyncClient(timeout=60.0) as client:
            login = await client.post(
                f"http://127.0.0.1:{console_port}/api/v1/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD},
                headers={"Origin": ORIGIN},
            )
            csrf = login.json()["data"]["csrf_token"]
            headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
            base = f"http://127.0.0.1:{console_port}/api/v1"

            async def discover(body: dict) -> dict:
                response = await client.post(
                    f"{base}/provider-presets/discover-models", json=body, headers=headers
                )
                return {"status": response.status_code, "body": response.json()}

            # 场景 1：上游要求密钥 → 无密钥 401 分类；带 1 字符密钥成功
            mock, port = start_mock({"MOCK_LLM_REQUIRE_KEY": "1",
                                     "MOCK_LLM_MODELS": "mock-small,local-ft-7b"})
            try:
                await wait_http(f"http://127.0.0.1:{port}/health")
                evidence["upstream_requires_key_no_key"] = await discover(
                    {"base_url": f"http://127.0.0.1:{port}/v1", "timeout_ms": 5000}
                )
                evidence["upstream_requires_key_short_key"] = await discover(
                    {"base_url": f"http://127.0.0.1:{port}/v1", "api_key": "k", "timeout_ms": 5000}
                )
            finally:
                stop_mock(mock)

            # 场景 2：非 OpenAI 兼容响应（只能由 mock 内部场景产生真实 HTTP 报文）
            mock, port = start_mock({"MOCK_LLM_MODELS_SCENARIO": "incompatible"})
            try:
                await wait_http(f"http://127.0.0.1:{port}/health")
                evidence["upstream_incompatible"] = await discover(
                    {"base_url": f"http://127.0.0.1:{port}/v1", "timeout_ms": 5000}
                )
            finally:
                stop_mock(mock)

            # 场景 3：上游慢 → Console 端超时分类（请求级 timeout_ms 覆盖）
            mock, port = start_mock({"MOCK_LLM_MODELS_SCENARIO": "timeout",
                                     "MOCK_LLM_TIMEOUT_SECONDS": "4"})
            try:
                await wait_http(f"http://127.0.0.1:{port}/health")
                evidence["upstream_timeout"] = await discover(
                    {"base_url": f"http://127.0.0.1:{port}/v1", "timeout_ms": 1000}
                )
            finally:
                stop_mock(mock)
                mock = None

            audit = await client.get(f"{base}/audit-events?page_size=50", headers=headers)
            items = audit.json()["items"]
            evidence["audit_discover_events"] = [
                {"action": e["action"], "outcome": e["outcome"], "detail": e["detail"]}
                for e in items if e["action"] == "provider.preset.discover_models"
            ]
            evidence["audit_contains_plaintext_key"] = any(
                "Bearer k" in json.dumps(e, ensure_ascii=False) for e in items
            )
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        if mock is not None:
            stop_mock(mock)

    out = scratch / "evidence.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
