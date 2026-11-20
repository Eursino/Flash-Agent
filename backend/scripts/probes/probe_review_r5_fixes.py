"""复审遗留快修（MAJOR-01 + MINOR-01/02/05/06）真实 HTTP 证据探针。

用法：::

    .venv/bin/python scripts/probes/probe_review_r5_fixes.py --out docs/evidence/review_r5_fixes.json

真起 uvicorn（真实 TCP，非 in-process TestClient）+ Alembic 迁移后的真实 SQLite，
逐项记录状态码 / 错误码 / 字段回读，用于证明：

1. MAJOR-01：``PATCH`` 只改名、只改 base_url、``GET → PATCH`` 往返、单字段 PATCH
   全部 200，且未提交字段保持不变；
2. MINOR-01：group-scope 的 config_editor 调 discover-models 被 403；
3. MINOR-02/05：云元数据地址 / query 串在**出站前**被 400 拒绝（记录耗时证明未发起连接）；
4. MINOR-06：删除被 Provider 引用的密钥 → 409 + 引用清单。

本脚本不做断言（便于对任意 commit 复跑对照），结果全部落到 JSON。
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
from typing import Any

import httpx
import uvicorn

ADMIN_PASSWORD = "AdminPassw0rd!2026"
ORIGIN = "http://localhost:5173"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, app: Any) -> None:
        self.port = free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="critical")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 20
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))
    os.environ.setdefault("FA_MASTER_KEY", "probe-master-key-with-32-characters!!!!")

    from alembic import command
    from alembic.config import Config

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.db.models import Role, User, UserRole
    from console.main import create_app
    from console.security import secretbox
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode

    secretbox.reset_key_cache()

    workdir = Path(tempfile.mkdtemp(prefix="fa-r5-probe-"))
    (workdir / "backups").mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite:///{workdir / 'console.db'}"
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    settings = Settings(
        env="probe",
        database_url=db_url,
        backup_dir=str(workdir / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=5,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
    )
    app = create_app(settings)
    with app.state.session_factory() as db:
        bootstrap(db, admin_username="admin", admin_password=ADMIN_PASSWORD)
        editor_role = db.query(Role).filter(Role.code == RoleCode.CONFIG_EDITOR.value).one()
        db.add(
            User(
                id="user-group-editor", username="groupeditor", display_name="groupeditor",
                password_hash=hash_password("GroupEditorPassw0rd!2026"), status="active",
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            )
        )
        db.flush()
        # 只授 runtime_group 范围（无全局 grant）
        db.add(
            UserRole(user_id="user-group-editor", role_id=editor_role.id,
                     scope_type="runtime_group", scope_id="group-under-test")
        )
        db.commit()

    report: dict[str, Any] = {"root": str(root), "cases": {}}
    server = Server(app)
    server.start()
    try:
        with httpx.Client(base_url=server.url, timeout=30) as client:
            login = client.post(
                "/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD},
                headers={"Origin": ORIGIN},
            )
            csrf = login.json()["data"]["csrf_token"]
            admin = {"X-CSRF-Token": csrf, "Origin": ORIGIN}
            report["login_status"] = login.status_code

            body = {
                "name": "r5-probe",
                "base_url": "http://mock-llm:8090/v1",
                "model_id": "mock-small",
                "provider_kind": "openai_compatible",
                "options": {
                    "context_window_tokens": 262144, "timeout_ms": 120000,
                    "max_tokens": 4096, "temperature": 0.7, "stream": True,
                },
            }
            created = client.post("/api/v1/provider-presets", json=body, headers=admin)
            if created.status_code != 201:
                # 基线对照：老提交只认 PV-004 白名单键，用最小负载保证能建出来，
                # 这样 PATCH 往返的「before」才有对照物
                legacy = {
                    "name": "r5-probe",
                    "base_url": "http://mock-llm:8090/v1",
                    "model_id": "mock-small",
                    "provider_kind": "openai_compatible",
                    "options": {"max_tokens": 4096, "temperature": 0.7, "stream": True},
                }
                report["cases"]["create_first_attempt"] = {
                    "status": created.status_code, "error": created.json().get("error"),
                }
                created = client.post("/api/v1/provider-presets", json=legacy, headers=admin)
            if created.status_code != 201:
                raise SystemExit(f"create failed: {created.status_code} {created.text[:300]}")
            report["cases"]["create"] = {
                "status": created.status_code,
                "options": created.json().get("data", {}).get("options"),
            }
            preset = created.json()["data"]
            pid = preset["id"]
            report["cases"]["create_options_has_capabilities"] = (
                "capabilities" in preset["options"]
            )

            # 1) 只改名（基线 400「未知选项: ['capabilities']」）
            renamed = client.patch(
                f"/api/v1/provider-presets/{pid}", json={"name": "r5-probe-renamed"},
                headers=admin,
            )
            report["cases"]["patch_name_only"] = {
                "status": renamed.status_code,
                "name": renamed.json().get("data", {}).get("name"),
                "context_window_tokens": renamed.json().get("data", {}).get("options", {}).get(
                    "context_window_tokens"
                ),
                "error": renamed.json().get("error"),
            }

            # 2) 只改 base_url
            rebased = client.patch(
                f"/api/v1/provider-presets/{pid}", json={"base_url": "http://other-llm:8080/v1"},
                headers=admin,
            )
            report["cases"]["patch_base_url_only"] = {
                "status": rebased.status_code,
                "base_url": rebased.json().get("data", {}).get("base_url"),
                "context_window_tokens": rebased.json().get("data", {}).get("options", {}).get(
                    "context_window_tokens"
                ),
            }

            # 3) GET → PATCH 往返（GET 载荷含 capabilities 原样提交）
            detail = client.get(f"/api/v1/provider-presets/{pid}", headers=admin).json()["data"]
            roundtrip = client.patch(
                f"/api/v1/provider-presets/{pid}", json={"options": detail["options"]},
                headers=admin,
            )
            report["cases"]["patch_get_roundtrip"] = {
                "status": roundtrip.status_code,
                "error": roundtrip.json().get("error"),
            }

            # 4) 单字段 PATCH → GET 一致
            single = client.patch(
                f"/api/v1/provider-presets/{pid}", json={"options": {"max_tokens": 512}},
                headers=admin,
            )
            readback = client.get(f"/api/v1/provider-presets/{pid}", headers=admin).json()["data"]
            report["cases"]["patch_single_option"] = {
                "status": single.status_code,
                "max_tokens": readback["options"].get("max_tokens"),
                "context_window_tokens": readback["options"].get("context_window_tokens"),
                "timeout_ms": readback["options"].get("timeout_ms"),
                "options_equal_to_get": readback["options"].get("capabilities")
                == detail["options"].get("capabilities"),
            }

            # 5) MINOR-01：group-scope config_editor（独立会话，避免同 host cookie 互相覆盖）
            with httpx.Client(base_url=server.url, timeout=30) as editor_client:
                editor_login = editor_client.post(
                    "/api/v1/auth/login",
                    json={"username": "groupeditor", "password": "GroupEditorPassw0rd!2026"},
                    headers={"Origin": ORIGIN},
                )
                editor = {
                    "X-CSRF-Token": editor_login.json()["data"]["csrf_token"],
                    "Origin": ORIGIN,
                }
                editor_discover = editor_client.post(
                    "/api/v1/provider-presets/discover-models",
                    json={"base_url": "http://mock-llm:8090/v1"}, headers=editor,
                )
                report["cases"]["group_scope_editor_discover"] = {
                    "status": editor_discover.status_code,
                    "error": editor_discover.json().get("error"),
                }

            # 6) MINOR-02/05：元数据地址 / query 在出站前被拒（记录耗时）
            for label, target in (
                ("metadata_ip", "http://169.254.169.254/latest/meta-data"),
                ("ipv6_link_local", "http://[fe80::1]/v1"),
                ("query_string", "http://127.0.0.1:9/v1?x=1"),
            ):
                started = time.perf_counter()
                resp = client.post(
                    "/api/v1/provider-presets/discover-models",
                    json={"base_url": target, "timeout_ms": 1000}, headers=admin,
                )
                elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
                report["cases"][f"discover_{label}"] = {
                    "base_url": target,
                    "status": resp.status_code,
                    "error_code": resp.json().get("error", {}).get("code"),
                    "message": resp.json().get("error", {}).get("message"),
                    "elapsed_ms": elapsed_ms,
                }

            # 7) MINOR-06：被 Provider 引用的密钥删除 → 409 + 引用清单
            secret = client.post(
                "/api/v1/secrets", json={"name": "r5.probe.key", "value": "zk9"}, headers=admin,
            )
            report["cases"]["create_secret"] = {
                "status": secret.status_code, "body": secret.text[:300],
            }
            if secret.status_code != 201:
                # 基线对照（CR-001 之前）短密钥会被拒：照实记录，跳过删除用例
                report["cases"]["delete_referenced_secret"] = {
                    "skipped": "secret create failed", "status": secret.status_code,
                    "error": secret.json().get("error"),
                }
                secret_create_failed = True
            else:
                secret_create_failed = False
            if not secret_create_failed:
                secret_id = secret.json()["data"]["id"]
                bound = client.patch(
                    f"/api/v1/provider-presets/{pid}", json={"secret_ref_id": secret_id},
                    headers=admin,
                )
                denied = client.delete(f"/api/v1/secrets/{secret_id}", headers=admin)
                report["cases"]["delete_referenced_secret"] = {
                    "bind_status": bound.status_code,
                    "status": denied.status_code,
                    "error": denied.json().get("error"),
                }
                unlinked = client.patch(
                    f"/api/v1/provider-presets/{pid}", json={"secret_ref_id": None}, headers=admin,
                )
                deleted = client.delete(f"/api/v1/secrets/{secret_id}", headers=admin)
                report["cases"]["delete_after_unlink"] = {
                    "unlink_status": unlinked.status_code,
                    "delete_status": deleted.status_code,
                }
    finally:
        server.stop()

    out = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(out + "\n", encoding="utf-8")
        print(f"written: {args.out}")
    print(json.dumps({k: v.get("status") if isinstance(v, dict) else v
                      for k, v in report["cases"].items()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
