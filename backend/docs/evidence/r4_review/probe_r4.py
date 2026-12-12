"""后端第 4 轮（测试反馈修复复审）独立探针。

真实 uvicorn Console + 真实（自建）上游桩进程 + 真实 SQLite（Alembic 迁移）。
不使用任何 in-process TestClient，不复用被审方证据脚本。

用法：在 backend/flash-agent-backend 下
    .venv/bin/python <this file> --out <json path>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))
SCRATCH = Path("/opt/data/profiles/backend_reviewer/cache/scratch/r4")

ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "ReviewPassw0rd!2026"
INLINE_KEY = "inline-zk9-abc"
SHORT_SECRET = "zk9"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_http(url: str, timeout: float = 30.0) -> None:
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
        except httpx.HTTPError as exc:
            last = repr(exc)
        await asyncio.sleep(0.2)
    raise RuntimeError(f"service not ready: {url} last={last}")


class Session:
    def __init__(self, client, base: str) -> None:
        self.client = client
        self.base = base
        self.headers: dict[str, str] = {}

    async def login(self, username: str, password: str) -> int:
        response = await self.client.post(
            f"{self.base}/auth/login",
            json={"username": username, "password": password},
            headers={"Origin": ORIGIN},
        )
        if response.status_code == 200:
            data = response.json()["data"]
            self.headers = {"Origin": ORIGIN, "X-CSRF-Token": data["csrf_token"]}
        return response.status_code

    async def post(self, path: str, payload: Any = None):
        return await self.client.post(f"{self.base}{path}", json=payload, headers=self.headers)

    async def get(self, path: str):
        return await self.client.get(f"{self.base}{path}", headers=self.headers)

    async def patch(self, path: str, payload: Any):
        return await self.client.patch(f"{self.base}{path}", json=payload, headers=self.headers)


def brief(response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = response.text[:300]
    return {"status": response.status_code, "body": body}


async def main(out_path: Path) -> int:
    import httpx
    import uvicorn
    from alembic import command
    from alembic.config import Config as AlembicConfig

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.main import create_app

    os.environ["FA_MASTER_KEY"] = "review-master-key-with-32-characters!!!"

    SCRATCH.mkdir(parents=True, exist_ok=True)
    db_path = SCRATCH / "review.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    # ---- 上游桩 ----
    up_port = free_port()
    up_proc = subprocess.Popen(
        [str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn", "stub_upstream:app",
         "--app-dir", str(SCRATCH), "--host", "127.0.0.1", "--port", str(up_port),
         "--log-level", "error"],
        cwd=str(ROOT), env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    upstream = f"http://127.0.0.1:{up_port}"

    # ---- Console 日志（用于验证密钥不落日志）----
    log_path = SCRATCH / "console.log"
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)
    file_handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    logging.root.addHandler(file_handler)
    logging.root.addHandler(logging.StreamHandler(sys.stderr))
    logging.root.setLevel(logging.DEBUG)

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")

    settings = Settings(
        env="test",
        database_url=f"sqlite:///{db_path}",
        backup_dir=str(SCRATCH / "backups"),
        session_secret="review-secret-key-with-at-least-32-chars",
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=200,
        control_enabled=False,
    )
    app = create_app(settings)
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    results: dict[str, Any] = {"upstream": upstream, "console": f"http://127.0.0.1:{port}"}
    try:
        await wait_http(f"{upstream}/ok/v1/models")
        await wait_http(f"http://127.0.0.1:{port}/health")
        base = f"http://127.0.0.1:{port}/api/v1"
        async with httpx.AsyncClient(timeout=60.0) as client:
            admin = Session(client, base)
            assert await admin.login("admin", ADMIN_PASSWORD) == 200
            r = results

            # 建三个角色用户
            for name, role in (("editor1", "config_editor"), ("tester1", "tester"), ("viewer1", "viewer")):
                created = await admin.post("/users", {
                    "username": name, "password": "UserPassw0rd!2026", "roles": [role],
                })
                r[f"user_{role}_create"] = brief(created)

            def preset_payload(name: str, options: dict, *, url: str, **extra) -> dict:
                payload = {
                    "name": name, "base_url": url, "model_id": "mock-small",
                    "provider_kind": "openai_compatible", "options": options,
                }
                payload.update(extra)
                return payload

            # ---------------- BUG-001 ----------------
            original = preset_payload(
                "bug001-original", {
                    "context_window_tokens": 32768, "timeout_ms": 120000,
                    "max_tokens": 4096, "temperature": 0.7, "stream": True,
                    "enable_thinking": False, "reasoning_effort": "none", "extra_params": {},
                }, url=f"{upstream}/ok/v1", secret_ref_id=None,
            )
            created = await admin.post("/provider-presets", original)
            r["bug001_create"] = brief(created)
            preset_id = created.json()["data"]["id"] if created.status_code == 201 else None
            if preset_id:
                got = await admin.get(f"/provider-presets/{preset_id}")
                r["bug001_readback"] = brief(got)
                r["bug001_readback_options"] = got.json()["data"].get("options")
                r["bug001_chain_vendor"] = got.json()["data"].get("vendor")

            # 历史别名入参
            alias = await admin.post("/provider-presets", preset_payload(
                "bug001-alias", {"context_window": 65536, "timeout_seconds": 30},
                url=f"{upstream}/ok/v1"))
            r["alias_accept"] = brief(alias)
            if alias.status_code == 201:
                r["alias_readback_options"] = alias.json()["data"]["options"]

            conflict = await admin.post("/provider-presets", preset_payload(
                "bug001-conflict", {"context_window": 65536, "context_window_tokens": 32768},
                url=f"{upstream}/ok/v1"))
            r["alias_conflict"] = brief(conflict)

            unknown = await admin.post("/provider-presets", preset_payload(
                "bug001-unknown", {"context_window_tokens": 32768, "shell_command": "rm -rf /"},
                url=f"{upstream}/ok/v1"))
            r["unknown_key_rejected"] = brief(unknown)

            # PATCH 路径同样接受规范字段（写路径不止 POST）
            patch_target = await admin.post("/provider-presets", preset_payload(
                "bug001-patch-target", {"context_window_tokens": 32768, "timeout_ms": 5000},
                url=f"{upstream}/ok/v1"))
            if patch_target.status_code == 201:
                target_id = patch_target.json()["data"]["id"]
                patched = await admin.patch(f"/provider-presets/{target_id}", {
                    "options": {"context_window_tokens": 524288, "timeout_ms": 90000}})
                r["bug001_patch"] = brief(patched)
                if patched.status_code == 200:
                    r["bug001_patch_options"] = patched.json()["data"]["options"]

            # ---------------- CR-001 ----------------
            one_char = await admin.post("/secrets", {"name": "review.short", "value": SHORT_SECRET})
            r["cr001_one_char_secret"] = brief(one_char)
            short_secret_id = one_char.json()["data"]["id"] if one_char.status_code < 300 else None

            empty_secret = await admin.post("/secrets", {"name": "review.empty", "value": ""})
            r["cr001_empty_secret"] = brief(empty_secret)

            if short_secret_id:
                rotated = await admin.post(f"/secrets/{short_secret_id}/rotate",
                                           {"value": "z"})
                r["cr001_rotate_one_char"] = brief(rotated)

            no_key = await admin.post("/provider-presets", preset_payload(
                "cr001-no-key", {"context_window_tokens": 2048, "timeout_ms": 5000},
                url=f"{upstream}/ok/v1"))
            r["cr001_provider_no_secret"] = brief(no_key)

            null_key = await admin.post("/provider-presets", preset_payload(
                "cr001-null-key", {"context_window_tokens": 2048, "timeout_ms": 5000},
                url=f"{upstream}/ok/v1", secret_ref_id=None))
            r["cr001_provider_null_secret"] = brief(null_key)

            with_key = await admin.post("/provider-presets", preset_payload(
                "cr001-with-short-key", {"context_window_tokens": 8192, "timeout_ms": 5000},
                url=f"{upstream}/ok/v1", secret_ref_id=short_secret_id))
            r["cr001_provider_with_short_key"] = brief(with_key)
            with_key_id = with_key.json()["data"]["id"] if with_key.status_code == 201 else None

            # ---------------- CR-002 ----------------
            for label, value in (("lower_2048", 2048), ("upper_1048576", 1048576),
                                 ("over_1048577", 1048577), ("under_2047", 2047)):
                response = await admin.post("/provider-presets", preset_payload(
                    f"cr002-{label}", {"context_window_tokens": value, "timeout_ms": 5000},
                    url=f"{upstream}/ok/v1"))
                r[f"cr002_{label}"] = brief(response)

            timeout_low = await admin.post("/provider-presets", preset_payload(
                "cr002-timeout-low", {"context_window_tokens": 32768, "timeout_ms": 999},
                url=f"{upstream}/ok/v1"))
            r["cr002_timeout_999"] = brief(timeout_low)
            timeout_high = await admin.post("/provider-presets", preset_payload(
                "cr002-timeout-high", {"context_window_tokens": 32768, "timeout_ms": 600001},
                url=f"{upstream}/ok/v1"))
            r["cr002_timeout_600001"] = brief(timeout_high)
            timeout_edge = await admin.post("/provider-presets", preset_payload(
                "cr002-timeout-edge", {"context_window_tokens": 32768, "timeout_ms": 600000},
                url=f"{upstream}/ok/v1"))
            r["cr002_timeout_600000"] = brief(timeout_edge)

            # OpenAPI
            spec = (await client.get(f"http://127.0.0.1:{port}/openapi.json")).json()
            schemas = spec["components"]["schemas"]
            r["openapi_paths"] = len(spec["paths"])
            r["openapi_discover_present"] = "/api/v1/provider-presets/discover-models" in spec["paths"]
            r["openapi_context_schema"] = schemas["ProviderPresetCreate"]["properties"]["options"].get(
                "properties", {}).get("context_window_tokens")
            r["openapi_options_props"] = sorted(
                schemas["ProviderPresetCreate"]["properties"]["options"].get("properties", {})
            )
            r["openapi_secret_minlength"] = schemas["SecretCreate"]["properties"]["value"].get("minLength")
            r["openapi_rotate_minlength"] = schemas["SecretRotate"]["properties"]["value"].get("minLength")
            r["openapi_discover_request"] = sorted(
                schemas.get("ProviderDiscoverModelsRequest", {}).get("properties", {})
            )

            # ---------------- CR-003 ----------------
            async def discover(payload: dict, session: Session | None = None):
                return await (session or admin).post("/provider-presets/discover-models", payload)

            r["cr003_inline"] = brief(await discover({"base_url": f"{upstream}/echo/v1",
                                                     "api_key": INLINE_KEY, "timeout_ms": 5000}))
            r["cr003_none"] = brief(await discover({"base_url": f"{upstream}/echo/v1",
                                                   "timeout_ms": 5000}))
            if short_secret_id:
                r["cr003_secret_ref"] = brief(await discover({
                    "base_url": f"{upstream}/echo/v1", "secret_ref_id": short_secret_id,
                    "timeout_ms": 5000}))
            if with_key_id:
                r["cr003_preset"] = brief(await discover({"preset_id": with_key_id, "timeout_ms": 5000}))
            if preset_id:
                r["cr003_preset_no_key"] = brief(await discover({"preset_id": preset_id,
                                                                "timeout_ms": 5000}))

            # 错误分类
            r["cr003_401"] = brief(await discover({"base_url": f"{upstream}/auth/v1",
                                                  "timeout_ms": 3000}))
            r["cr003_403"] = brief(await discover({"base_url": f"{upstream}/forbidden/v1",
                                                  "timeout_ms": 3000}))
            r["cr003_500"] = brief(await discover({"base_url": f"{upstream}/err500/v1",
                                                  "timeout_ms": 3000}))
            r["cr003_notjson"] = brief(await discover({"base_url": f"{upstream}/notjson/v1",
                                                      "timeout_ms": 3000}))
            r["cr003_empty"] = brief(await discover({"base_url": f"{upstream}/empty/v1",
                                                    "timeout_ms": 3000}))
            r["cr003_timeout"] = brief(await discover({"base_url": f"{upstream}/slow/v1",
                                                      "timeout_ms": 1000}))
            r["cr003_network"] = brief(await discover({"base_url": f"http://127.0.0.1:{free_port()}/v1",
                                                      "timeout_ms": 2000}))
            r["cr003_404"] = brief(await discover({"base_url": f"{upstream}/nope/model",
                                                  "timeout_ms": 3000}))
            r["cr003_redirect"] = brief(await discover({"base_url": f"{upstream}/redirect/v1",
                                                       "timeout_ms": 3000}))
            r["cr003_big"] = brief(await discover({"base_url": f"{upstream}/big/v1",
                                                  "timeout_ms": 5000}))
            r["cr003_dirty"] = brief(await discover({"base_url": f"{upstream}/dirty/v1",
                                                    "timeout_ms": 3000}))

            # 入参歧义
            r["cr003_conflict_target"] = brief(await discover({"base_url": f"{upstream}/ok/v1",
                                                              "preset_id": preset_id or "x"}))
            r["cr003_no_target"] = brief(await discover({}))
            r["cr003_cred_conflict"] = brief(await discover(
                {"base_url": f"{upstream}/ok/v1", "api_key": INLINE_KEY,
                 "secret_ref_id": short_secret_id}))
            r["cr003_preset_missing"] = brief(await discover({"preset_id": "does-not-exist"}))
            r["cr003_secret_missing"] = brief(await discover(
                {"base_url": f"{upstream}/ok/v1", "secret_ref_id": "does-not-exist"}))
            r["cr003_timeout_ms_low"] = brief(await discover({"base_url": f"{upstream}/ok/v1",
                                                             "timeout_ms": 999}))
            r["cr003_timeout_ms_high"] = brief(await discover({"base_url": f"{upstream}/ok/v1",
                                                              "timeout_ms": 600001}))

            # SSRF 边界
            r["ssrf_userinfo"] = brief(await discover(
                {"base_url": f"http://user:pass@127.0.0.1:{up_port}/ok/v1"}))
            r["ssrf_file_scheme"] = brief(await discover({"base_url": "file:///etc/passwd"}))
            r["ssrf_metadata_ip"] = brief(await discover(
                {"base_url": "http://169.254.169.254/latest/meta-data", "timeout_ms": 1500}))
            r["ssrf_private_ok"] = brief(await discover({"base_url": f"{upstream}/ok/v1",
                                                        "timeout_ms": 3000}))

            # 权限负例
            for name, role in (("editor1", "config_editor"), ("tester1", "tester"), ("viewer1", "viewer")):
                other = Session(client, base)
                status = await other.login(name, "UserPassw0rd!2026")
                r[f"login_{role}"] = status
                r[f"perm_{role}_discover"] = brief(await discover(
                    {"base_url": f"{upstream}/ok/v1", "timeout_ms": 3000}, other))
                # 登录后恢复 admin 会话（同一 httpx client，cookie 会被覆盖）
                assert await admin.login("admin", ADMIN_PASSWORD) == 200

            # BUG-001 还要求 ProviderPreset 写权限：config_editor 负例（已知既有问题，记录口径）
            editor = Session(client, base)
            await editor.login("editor1", "UserPassw0rd!2026")
            r["perm_config_editor_create_preset"] = brief(await editor.post(
                "/provider-presets", preset_payload(
                    "ed-preset", {"context_window_tokens": 32768, "timeout_ms": 5000},
                    url=f"{upstream}/ok/v1")))
            assert await admin.login("admin", ADMIN_PASSWORD) == 200

            # 审计
            audit = await admin.get("/audit-events?page_size=100")
            r["audit_status"] = audit.status_code
            if audit.status_code == 200:
                items = audit.json()["items"]
            else:
                items = []
                r["audit_error"] = brief(audit)
            discover_audit = await admin.get(
                "/audit-events?action=provider.preset.discover_models&page_size=100")
            r["audit_discover_status"] = discover_audit.status_code
            discover_items = discover_audit.json().get("items", []) if discover_audit.status_code == 200 else []
            r["audit_discover_total"] = discover_audit.json().get("total") if discover_audit.status_code == 200 else None
            r["audit_actions"] = sorted({i["action"] for i in items})
            text = json.dumps(items, ensure_ascii=False) + json.dumps(discover_items, ensure_ascii=False)
            r["audit_discover_event_sample"] = discover_items[:2]
            r["audit_discover_outcomes"] = sorted({i["outcome"] for i in discover_items})
            r["audit_contains_inline_key"] = INLINE_KEY in text
            r["audit_contains_short_secret"] = SHORT_SECRET in text
            r["audit_total"] = len(items)

            # 请求体日志检查（日志文件）
            file_handler.flush()
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            r["log_contains_inline_key"] = INLINE_KEY in log_text
            r["log_contains_short_secret"] = SHORT_SECRET in log_text
            r["log_bytes"] = len(log_text)

            # 存储层：options_json 是否规范名
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute(
                    "SELECT name, options_json FROM fa_provider_presets ORDER BY name"
                ).fetchall()
            r["stored_options"] = {name: json.loads(options) for name, options in rows}
            r["stored_secret_cipher_has_plaintext"] = False
            with sqlite3.connect(db_path) as conn:
                secrets = conn.execute("SELECT name, encrypted_value FROM fa_secrets").fetchall()

            def _as_text(raw) -> str:
                if isinstance(raw, bytes):
                    return raw.decode("utf-8", errors="replace")
                return str(raw or "")

            r["stored_secret_cipher_has_plaintext"] = any(
                SHORT_SECRET in _as_text(ciphertext) or INLINE_KEY in _as_text(ciphertext)
                for _, ciphertext in secrets
            )

    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=20)
        up_proc.terminate()
        try:
            up_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            up_proc.kill()

    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[probe] wrote {out_path}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(SCRATCH / "probe.json"))
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(Path(args.out))))
