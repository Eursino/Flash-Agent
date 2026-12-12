"""日志泄露探针：真实 Console 进程内运行，捕获 flashagent.* 全部日志记录，
验证 inline api_key / 短密钥明文不出现在任何日志记录里。

同时用 5xx（触发 logger.exception）路径确认日志捕获本身是通的（否则「没搜到」不算证据）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
SCRATCH = Path("/opt/data/profiles/backend_reviewer/cache/scratch/r4")
sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "ReviewPassw0rd!2026"
INLINE_KEY = "inline-zzqx-9876"
SHORT_SECRET = "q7"


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.messages.append(self.format(record))
        except Exception:  # noqa: BLE001
            pass


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_http(url: str, timeout: float = 30.0) -> None:
    import httpx

    for _ in range(int(timeout * 5)):
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                if (await client.get(url)).status_code < 500:
                    return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    raise RuntimeError(f"not ready {url}")


async def main() -> int:
    import httpx
    import uvicorn
    from alembic import command
    from alembic.config import Config as AlembicConfig

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    os.environ["FA_MASTER_KEY"] = "review-master-key-with-32-characters!!"
    SCRATCH.mkdir(parents=True, exist_ok=True)
    db_path = SCRATCH / "logs.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    capture = Capture()
    capture.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    up_port = free_port()
    up = subprocess.Popen(
        [str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn", "stub_upstream:app",
         "--app-dir", str(SCRATCH), "--host", "127.0.0.1", "--port", str(up_port),
         "--log-level", "error"],
        cwd=str(ROOT), env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    upstream = f"http://127.0.0.1:{up_port}"

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")

    # Alembic 的 fileConfig 会重置 root handlers —— 必须在迁移之后再挂捕获器
    root = logging.getLogger()
    root.handlers = [capture]
    root.setLevel(logging.DEBUG)
    for name in ("flashagent", "flashagent.console", "flashagent.console.api.middleware"):
        logger_obj = logging.getLogger(name)
        logger_obj.setLevel(logging.DEBUG)
        logger_obj.disabled = False
        logger_obj.propagate = True
        logger_obj.handlers = []

    settings = Settings(
        env="test", database_url=f"sqlite:///{db_path}", backup_dir=str(SCRATCH / "backups"),
        session_secret="review-secret-key-with-at-least-32-chars", cookie_secure=False,
        allowed_origins=ORIGIN, login_rate_limit_window=60, login_rate_limit_max=200,
        control_enabled=False,
    )
    app = create_app(settings)
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="debug"))
    task = asyncio.create_task(server.serve())
    result: dict[str, object] = {}
    try:
        await wait_http(f"{upstream}/ok/v1/models")
        await wait_http(f"http://127.0.0.1:{port}/health")
        base = f"http://127.0.0.1:{port}/api/v1"
        async with httpx.AsyncClient(timeout=60.0) as client:
            login = await client.post(f"{base}/auth/login",
                                      json={"username": "admin", "password": ADMIN_PASSWORD},
                                      headers={"Origin": ORIGIN})
            csrf = login.json()["data"]["csrf_token"]
            headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
            mark = len(capture.messages)

            r1 = await client.post(f"{base}/provider-presets/discover-models",
                                   json={"base_url": f"{upstream}/echo/v1",
                                         "api_key": INLINE_KEY, "timeout_ms": 5000},
                                   headers=headers)
            result["inline_discover_status"] = r1.status_code
            r2 = await client.post(f"{base}/secrets",
                                   json={"name": "logprobe.secret", "value": SHORT_SECRET},
                                   headers=headers)
            result["short_secret_status"] = r2.status_code
            secret_id = r2.json()["data"]["id"]
            r3 = await client.post(f"{base}/provider-presets/discover-models",
                                   json={"base_url": f"{upstream}/echo/v1",
                                         "secret_ref_id": secret_id, "timeout_ms": 5000},
                                   headers=headers)
            result["secret_ref_discover_status"] = r3.status_code
            # 触发 5xx 路径（logger.exception），验证日志捕获链路确实在工作
            r4 = await client.post(f"{base}/provider-presets/discover-models",
                                   json={"base_url": f"{upstream}/err500/v1",
                                         "timeout_ms": 3000},
                                   headers=headers)
            result["upstream_error_status"] = r4.status_code
            result["upstream_echo_seen"] = r1.json()["data"]["models"][0]["id"]

        await asyncio.sleep(0.5)
        tail = capture.messages[mark:]
        result["captured_records_total"] = len(capture.messages)
        result["captured_records_during_requests"] = len(tail)
        result["samples"] = tail[:8]
        joined = "\n".join(capture.messages)
        result["log_contains_inline_key"] = INLINE_KEY in joined
        result["log_contains_short_secret"] = ("Bearer " + SHORT_SECRET) in joined or (
            f"value={SHORT_SECRET}" in joined
        )
        result["log_contains_authorization_header"] = "authorization" in joined.lower()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=20)
        up.terminate()
        try:
            up.wait(timeout=10)
        except subprocess.TimeoutExpired:
            up.kill()

    out = SCRATCH / "probe_logs.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
