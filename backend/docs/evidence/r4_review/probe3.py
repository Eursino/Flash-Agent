"""补充探针 3：PATCH 往返一致性（GET 读回的 options 再 PATCH 回去 / 只改名）。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
SCRATCH = Path("/opt/data/profiles/backend_reviewer/cache/scratch/r4")
sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "ReviewPassw0rd!2026"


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


def brief(response):
    try:
        body = response.json()
    except ValueError:
        body = response.text[:200]
    return {"status": response.status_code, "body": body}


async def main() -> int:
    import httpx
    import uvicorn
    from alembic import command
    from alembic.config import Config as AlembicConfig

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    os.environ["FA_MASTER_KEY"] = "review-master-key-with-32-characters!!"
    db_path = SCRATCH / "probe3.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")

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
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    result: dict[str, object] = {}
    try:
        await wait_http(f"http://127.0.0.1:{port}/health")
        base = f"http://127.0.0.1:{port}/api/v1"
        async with httpx.AsyncClient(timeout=30.0) as client:
            login = await client.post(f"{base}/auth/login",
                                      json={"username": "admin", "password": ADMIN_PASSWORD},
                                      headers={"Origin": ORIGIN})
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["data"]["csrf_token"]}

            created = await client.post(f"{base}/provider-presets", json={
                "name": "p3-preset", "base_url": "http://127.0.0.1:9/v1",
                "model_id": "m", "provider_kind": "openai_compatible",
                "options": {"context_window_tokens": 32768, "timeout_ms": 5000},
            }, headers=headers)
            preset_id = created.json()["data"]["id"]
            result["create"] = brief(created)

            rename = await client.patch(f"{base}/provider-presets/{preset_id}",
                                        json={"name": "p3-renamed"}, headers=headers)
            result["patch_name_only"] = brief(rename)

            fetched = await client.get(f"{base}/provider-presets/{preset_id}", headers=headers)
            read_back = fetched.json()["data"]["options"]
            result["readback_options"] = read_back

            roundtrip = await client.patch(f"{base}/provider-presets/{preset_id}",
                                           json={"options": read_back}, headers=headers)
            result["patch_readback_options"] = brief(roundtrip)

            # 只改单个字段（前端可能只发一个键）——后端是全量替换语义
            single = await client.patch(f"{base}/provider-presets/{preset_id}",
                                        json={"options": {"context_window_tokens": 65536}},
                                        headers=headers)
            result["patch_single_option"] = brief(single)

            # base_url 带 query/fragment 的写路径
            weird = await client.post(f"{base}/provider-presets", json={
                "name": "p3-weird", "base_url": "http://127.0.0.1:9/v1?x=1",
                "model_id": "m", "options": {"context_window_tokens": 32768},
            }, headers=headers)
            result["base_url_with_query"] = brief(weird)

            # 发现端点 base_url 带 query
            disc = await client.post(f"{base}/provider-presets/discover-models",
                                     json={"base_url": "http://127.0.0.1:9/v1?x=1",
                                           "timeout_ms": 1500}, headers=headers)
            result["discover_base_url_with_query"] = brief(disc)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=20)

    out = SCRATCH / "probe3.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
