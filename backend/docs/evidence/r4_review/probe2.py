"""补充探针 2：preset 密钥复用实证、错误信息不回声密钥、写路径 SSRF 收紧、列表不泄密。"""

from __future__ import annotations

import asyncio
import json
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
SHORT_SECRET = "pp3"
INLINE_KEY = "inline-pp3-key"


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
    db_path = SCRATCH / "probe2.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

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
        await wait_http(f"{upstream}/echo/v1/models")
        await wait_http(f"http://127.0.0.1:{port}/health")
        base = f"http://127.0.0.1:{port}/api/v1"
        async with httpx.AsyncClient(timeout=60.0) as client:
            login = await client.post(f"{base}/auth/login",
                                      json={"username": "admin", "password": ADMIN_PASSWORD},
                                      headers={"Origin": ORIGIN})
            csrf = login.json()["data"]["csrf_token"]
            headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}

            secret = await client.post(f"{base}/secrets",
                                       json={"name": "probe2.key", "value": SHORT_SECRET},
                                       headers=headers)
            secret_id = secret.json()["data"]["id"]
            result["secret_list_no_plaintext"] = brief(await client.get(
                f"{base}/secrets?page_size=20", headers=headers))

            preset = await client.post(f"{base}/provider-presets", json={
                "name": "probe2-echo", "base_url": f"{upstream}/echo/v1",
                "model_id": "any", "provider_kind": "openai_compatible",
                "options": {"context_window_tokens": 32768, "timeout_ms": 5000},
                "secret_ref_id": secret_id,
            }, headers=headers)
            preset_id = preset.json()["data"]["id"]
            r = await client.post(f"{base}/provider-presets/discover-models",
                                  json={"preset_id": preset_id, "timeout_ms": 5000},
                                  headers=headers)
            result["preset_reuses_secret"] = brief(r)

            plain = await client.post(f"{base}/provider-presets", json={
                "name": "probe2-echo-nokey", "base_url": f"{upstream}/echo/v1",
                "model_id": "any", "provider_kind": "openai_compatible",
                "options": {"context_window_tokens": 32768, "timeout_ms": 5000},
            }, headers=headers)
            r = await client.post(f"{base}/provider-presets/discover-models",
                                  json={"preset_id": plain.json()["data"]["id"], "timeout_ms": 5000},
                                  headers=headers)
            result["preset_without_secret"] = brief(r)

            # preset + 显式 secret_ref 覆盖
            r = await client.post(f"{base}/provider-presets/discover-models",
                                  json={"preset_id": preset_id, "secret_ref_id": secret_id,
                                        "timeout_ms": 5000}, headers=headers)
            result["preset_plus_secret_ref"] = brief(r)

            # 超长 api_key 触发 422：错误体不得回显密钥内容
            long_key = "SECRETMATERIAL" + "x" * 9000
            r = await client.post(f"{base}/provider-presets/discover-models",
                                  json={"base_url": f"{upstream}/echo/v1", "api_key": long_key},
                                  headers=headers)
            result["api_key_too_long"] = brief(r)
            result["api_key_echoed"] = long_key in r.text or "SECRETMATERIAL" in r.text

            # 写路径也拒绝 userinfo
            r = await client.post(f"{base}/provider-presets", json={
                "name": "probe2-userinfo", "base_url": "http://u:p@127.0.0.1:9/v1",
                "model_id": "m", "options": {"context_window_tokens": 32768},
            }, headers=headers)
            result["write_path_userinfo"] = brief(r)

            # 未绑定 secret_ref 的 preset 在密钥被删后的发现行为（409/503 分类）
            doomed = await client.post(f"{base}/provider-presets", json={
                "name": "probe2-doomed", "base_url": f"{upstream}/echo/v1",
                "model_id": "any", "options": {"context_window_tokens": 32768},
                "secret_ref_id": secret_id,
            }, headers=headers)
            doomed_id = doomed.json()["data"]["id"]
            delete_secret = await client.delete(f"{base}/secrets/{secret_id}", headers=headers)
            result["delete_bound_secret"] = brief(delete_secret)
            r = await client.post(f"{base}/provider-presets/discover-models",
                                  json={"preset_id": doomed_id, "timeout_ms": 5000},
                                  headers=headers)
            result["discover_after_secret_delete"] = brief(r)

            # 分页列表：options 规范化在列表路径同样生效
            listed = await client.get(f"{base}/provider-presets?page_size=10", headers=headers)
            result["list_options_keys"] = [
                sorted(item["options"]) for item in listed.json()["items"]
            ] if listed.status_code == 200 else listed.status_code
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=20)
        up.terminate()
        try:
            up.wait(timeout=10)
        except subprocess.TimeoutExpired:
            up.kill()

    out = SCRATCH / "probe2.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
