"""BUG-001 / CR-001 / CR-003 真实请求复现脚本（真实 uvicorn Console + 真实 Mock LLM HTTP）。

用法（在 backend/flash-agent-backend 目录下）：
    .venv/bin/python /opt/data/profiles/backend_dev/cache/scratch/bug001_repro.py --label before

不做任何 mock 内部调用：Console 与 Mock LLM 都是真实 HTTP 服务，请求走 curl 等价链路。
"""

from __future__ import annotations

import argparse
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
    last: object = None
    while time.monotonic() < deadline:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(url)
                if response.status_code < 500:
                    return
                last = response.status_code
        except httpx.HTTPError as exc:  # noqa: PERF203
            last = repr(exc)
        await asyncio.sleep(0.2)
    raise RuntimeError(f"service not ready: {url} last={last}")


async def main(label: str) -> int:
    import httpx
    import uvicorn
    from alembic import command
    from alembic.config import Config as AlembicConfig

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    os.environ["FA_MASTER_KEY"] = "evidence-master-key-with-32-characters!!"

    scratch = Path("/opt/data/profiles/backend_dev/cache/scratch/evidence") / label
    scratch.mkdir(parents=True, exist_ok=True)
    db_path = scratch / "console.db"
    if db_path.exists():
        db_path.unlink()

    # ---- 1) 真实 Mock LLM（含 /v1/models） ----
    llm_port = free_port()
    llm_env = dict(os.environ)
    llm_env.setdefault("PYTHONPATH", str(ROOT))
    llm_proc = subprocess.Popen(
        [
            str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn",
            "mocks.mock_llm:app", "--host", "127.0.0.1", "--port", str(llm_port),
            "--log-level", "warning",
        ],
        cwd=str(ROOT), env=llm_env,
    )

    # ---- 2) 真实 Console（uvicorn，Alembic 迁移后的 SQLite） ----
    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")

    settings = Settings(
        env="test",
        database_url=f"sqlite:///{db_path}",
        backup_dir=str(scratch / "backups"),
        session_secret="evidence-secret-key-with-at-least-32-chars",
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=100,
        control_enabled=False,
    )
    app = create_app(settings)
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    console_port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=console_port, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    evidence: dict[str, object] = {"label": label}
    try:
        await wait_http(f"http://127.0.0.1:{llm_port}/health")
        await wait_http(f"http://127.0.0.1:{console_port}/health")
        evidence["mock_llm"] = f"http://127.0.0.1:{llm_port}"
        evidence["console"] = f"http://127.0.0.1:{console_port}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            login = await client.post(
                f"http://127.0.0.1:{console_port}/api/v1/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD},
                headers={"Origin": ORIGIN},
            )
            assert login.status_code == 200, login.text
            csrf = login.json()["data"]["csrf_token"]
            headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
            base = f"http://127.0.0.1:{console_port}/api/v1"

            # 前端 ProviderView.buildInput() 的真实负载（context_window_tokens/timeout_ms）
            payload = {
                "name": "mock-small-local",
                "base_url": f"http://127.0.0.1:{llm_port}/v1",
                "model_id": "mock-small",
                "provider_kind": "openai_compatible",
                "secret_ref_id": None,
                "options": {
                    "context_window_tokens": 32768,
                    "timeout_ms": 120000,
                    "max_tokens": 4096,
                    "temperature": 0.7,
                    "stream": True,
                    "enable_thinking": False,
                    "reasoning_effort": "none",
                    "extra_params": {},
                },
            }
            created = await client.post(f"{base}/provider-presets", json=payload, headers=headers)
            evidence["bug001_frontend_payload"] = {
                "request": payload,
                "status": created.status_code,
                "body": created.json(),
            }

            # CR-001：1 字符密钥（含 C0 控件字符校验口径之外的全部长度限制）
            short_secret = await client.post(
                f"{base}/secrets", json={"name": "short.key", "value": "k"}, headers=headers,
            )
            evidence["cr001_one_char_secret"] = {
                "status": short_secret.status_code,
                "body": short_secret.json(),
            }

            # CR-001：无密钥 Provider（不绑定 secret_ref）
            no_secret = await client.post(
                f"{base}/provider-presets",
                json={
                    "name": "local-no-key",
                    "base_url": f"http://127.0.0.1:{llm_port}/v1",
                    "model_id": "mock-small",
                    "provider_kind": "openai_compatible",
                    "options": {"context_window_tokens": 2048, "timeout_ms": 5000},
                },
                headers=headers,
            )
            evidence["cr001_no_secret_provider"] = {
                "status": no_secret.status_code,
                "body": no_secret.json(),
            }

            # CR-002：1M 上下文
            one_million = await client.post(
                f"{base}/provider-presets",
                json={
                    "name": "ctx-1m",
                    "base_url": f"http://127.0.0.1:{llm_port}/v1",
                    "model_id": "mock-small",
                    "provider_kind": "openai_compatible",
                    "options": {"context_window_tokens": 1048576, "timeout_ms": 5000},
                },
                headers=headers,
            )
            evidence["cr002_1m_context"] = {
                "status": one_million.status_code,
                "body": one_million.json(),
            }

            # CR-003：模型发现（无密钥、1 字符密钥、preset 引用）
            discover = await client.post(
                f"{base}/provider-presets/discover-models",
                json={"base_url": f"http://127.0.0.1:{llm_port}/v1", "timeout_ms": 5000},
                headers=headers,
            )
            evidence["cr003_discover_no_key"] = {
                "status": discover.status_code,
                "body": discover.json(),
            }
            discover_short_key = await client.post(
                f"{base}/provider-presets/discover-models",
                json={
                    "base_url": f"http://127.0.0.1:{llm_port}/v1",
                    "api_key": "k",
                    "timeout_ms": 5000,
                },
                headers=headers,
            )
            evidence["cr003_discover_short_key"] = {
                "status": discover_short_key.status_code,
                "body": discover_short_key.json(),
            }
            if no_secret.status_code == 201:
                preset_id = no_secret.json()["data"]["id"]
                by_preset = await client.post(
                    f"{base}/provider-presets/discover-models",
                    json={"preset_id": preset_id, "timeout_ms": 5000},
                    headers=headers,
                )
                evidence["cr003_discover_by_preset"] = {
                    "status": by_preset.status_code,
                    "body": by_preset.json(),
                }

            # CR-003：网络错误分类（未监听端口）
            dead = await client.post(
                f"{base}/provider-presets/discover-models",
                json={"base_url": f"http://127.0.0.1:{free_port()}/v1", "timeout_ms": 2000},
                headers=headers,
            )
            evidence["cr003_discover_network_error"] = {
                "status": dead.status_code,
                "body": dead.json(),
            }

            # 审计：确认无明文密钥落库
            audit = await client.get(f"{base}/audit-events?page_size=100", headers=headers)
            evidence["audit_status"] = audit.status_code
            if audit.status_code == 200:
                items = audit.json()["items"]
                evidence["audit_actions"] = sorted({i["action"] for i in items})
                text = json.dumps(items, ensure_ascii=False)
                evidence["audit_contains_plaintext_key"] = '\\"k\\"' in text or "Bearer k" in text
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        llm_proc.terminate()
        try:
            llm_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            llm_proc.kill()

    out = scratch / "evidence.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    print(f"\n[evidence] {out}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.label)))
