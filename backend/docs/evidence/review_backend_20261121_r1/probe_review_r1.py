"""复审独立探针（backend_reviewer，2026-11-21）：DEF-001/002/003/004/006 + 企微契约/RBAC。

不复用修复方的 probe_*（避免同源自证），全部走真实 HTTP API：
- 配置发布/回滚：POST /config-templates → /config-versions → validate → publish
                     → /runtimes/{id}/config:rollback → /state、/config:effective
- 运行时下发：直接调用 Console 的 CONFIG_FETCH 处理函数（WS 分发同一函数），
              再把 body 交给 Runtime 的 RuntimeStateStore 落盘，读 config.json 比对
- 心跳：调用 runtime_service.record_heartbeat（心跳分发同一函数）
- DEF-006/004：真实 POST /runtimes/{id}/tests，再调用控制面同一 sweep_expired
- 企微契约：settings-schema、未知键/边界/NaN、secret 明文扫描、>16 通道
- RBAC：未认证 401、viewer 403
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

RESULTS: dict[str, object] = {}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def migrate(db_url: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def start_provider_mock() -> tuple[HTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps({"data": [{"id": "mock-small"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):  # silence
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def body(**runner_over) -> dict:
    from shared.protocols.config_schema import default_runtime_config

    value = default_runtime_config()
    value["runner"].update(runner_over)
    return value


def bad_body(port: int) -> dict:
    value = body(max_model_calls=9)
    value["provider"] = {
        **value["provider"],
        "base_url": "http://127.0.0.1:9/v1",
        "model": "no-such-model",
    }
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    os.environ["FA_MASTER_KEY"] = "rv2-review-master-key-32-characters!"
    os.environ.pop("FA_LAST_GOOD_PROBE", None)
    workdir = Path("/dev/shm") / f"fa-rv2-{uuid.uuid4().hex[:8]}"
    workdir.mkdir(parents=True)
    db_url = f"sqlite:///{workdir / 'console.db'}"
    migrate(db_url)

    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=str(workdir / "backups"),
        session_secret="rv2-review-session-secret-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins="http://localhost:5173",
        db_fs_guard_enabled=False,
    )
    (workdir / "backups").mkdir(exist_ok=True)
    from console.db.bootstrap import bootstrap
    from console.db.base import create_db_engine, create_session_factory

    seed_engine = create_db_engine(db_url)
    seed_factory = create_session_factory(seed_engine)
    with seed_factory() as db:
        bootstrap(db, admin_username="admin", admin_password="AdminPassw0rd!2026")
        db.commit()
    seed_engine.dispose()

    app = create_app(settings)

    import logging

    import uvicorn

    log_path = workdir / "console.log"
    log_file = open(log_path, "w", encoding="utf-8")
    handler = logging.StreamHandler(log_file)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)

    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    provider_server, provider_port = start_provider_mock()
    provider_url = f"http://127.0.0.1:{provider_port}/v1"

    client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0)
    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                if client.get("/ready").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        else:
            RESULTS["error"] = "console not ready"
            return 2

        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPassw0rd!2026"},
        )
        RESULTS["login"] = login.status_code
        csrf = login.json()["data"]["csrf_token"]
        client.headers["X-CSRF-Token"] = csrf

        from console.db.models import Runtime
        from console.services import config_service, provider_health, runtime_service, test_service

        factory = app.state.session_factory

        def new_runtime(name: str) -> str:
            rid = str(uuid.uuid4())
            with factory() as db:
                db.add(
                    Runtime(
                        id=rid,
                        node_id=None,
                        name=name,
                        status="online",
                        runtime_version="0.1.0",
                        protocol_version="1.0",
                        capabilities_json='["wecom_ws","channels"]',
                        created_at="2026-11-21T00:00:00Z",
                        updated_at="2026-11-21T00:00:00Z",
                    )
                )
                db.commit()
            return rid

        def publish(rid: str, template_id: str | None, payload: dict, name: str) -> tuple[str, str]:
            if template_id is None:
                created = client.post(
                    "/api/v1/config-templates",
                    json={"name": name, "scope_type": "runtime", "scope_id": rid, "body": payload},
                )
                assert created.status_code == 201, created.text
                template_id = created.json()["data"]["id"]
            version = client.post(
                "/api/v1/config-versions",
                json={"template_id": template_id, "body": payload, "change_summary": name},
            )
            assert version.status_code == 201, version.text
            vid = version.json()["data"]["id"]
            validated = client.post(f"/api/v1/config-versions/{vid}/validate")
            assert validated.status_code == 200 and validated.json()["data"]["valid"], validated.text
            published = client.post(f"/api/v1/config-versions/{vid}/publish")
            assert published.status_code == 200, published.text
            return template_id, vid

        def heartbeat(rid: str, applied: str, last_good: str | None = None) -> dict:
            payload = {"status": "online", "applied_version_id": applied}
            if last_good:
                payload["last_good_version_id"] = last_good
            with factory() as db:
                result = runtime_service.record_heartbeat(
                    db, device_type="runtime", device_id=rid, payload=payload
                )
                db.commit()
                return {
                    "applied": result.applied_version_id,
                    "last_good": result.last_good_version_id,
                    "reconcile": result.reconcile_status,
                }

        def version_row(vid: str) -> dict:
            with factory() as db:
                from console.db.models import ConfigVersion

                row = db.get(ConfigVersion, vid)
                return {
                    "body_sha256": row.body_sha256,
                    "body": json.loads(row.body_json),
                    "version_no": row.version_no,
                }

        # ---------------- A. DEF-001/002 回滚与下发 ----------------
        runtime_a = new_runtime("rv2-def001")
        v1_body = body(max_model_calls=2)
        template_a, v1 = publish(runtime_a, None, v1_body, "rv2-tpl-a")
        RESULTS["A_apply_v1"] = heartbeat(runtime_a, v1, v1)
        v2_body = body(max_model_calls=3)
        _, v2 = publish(runtime_a, template_a, v2_body, "v2")
        RESULTS["A_apply_v2"] = heartbeat(runtime_a, v2, v2)
        v4_body = bad_body(provider_port)
        _, v4 = publish(runtime_a, template_a, v4_body, "v4-bad-unreachable")
        RESULTS["A_apply_v4"] = heartbeat(runtime_a, v4, v4)

        rollback = client.post(
            f"/api/v1/runtimes/{runtime_a}/config:rollback",
            json={"target_version_id": v1, "reason": "rv2 probe"},
            headers={"Idempotency-Key": f"rv2-rb-{uuid.uuid4()}"},
        )
        RESULTS["A_rollback_status"] = rollback.status_code
        RESULTS["A_rollback_body"] = rollback.json().get("data") if rollback.status_code < 400 else rollback.text[:400]

        state = client.get(f"/api/v1/runtimes/{runtime_a}/state")
        state_data = state.json()["data"]
        rec = state_data.get("reconcile") or {}
        effective = client.get(f"/api/v1/runtimes/{runtime_a}/config:effective")
        eff_data = effective.json()["data"]
        v1_sha = version_row(v1)["body_sha256"]
        RESULTS["A_state"] = {
            "status": state.status_code,
            "desired": state_data.get("desired_version_id"),
            "applied": state_data.get("applied_version_id"),
            "last_good": state_data.get("last_good_version_id"),
            "has_drift": rec.get("has_drift"),
            "reconcile": rec.get("reconcile_status"),
            "runtime_effective_sha": state_data.get("effective_config_sha256"),
            "desired_manifest_sha": (rec.get("desired_manifest") or {}).get("sha256"),
            "desired_manifest_version": (rec.get("desired_manifest") or {}).get("version_id"),
            "evaluated_sha": rec.get("evaluated_sha256"),
            "v1_body_sha": v1_sha,
            "applied_sha_equals_v1": state_data.get("effective_config_sha256") == v1_sha,
            "manifest_sha_equals_v1": (rec.get("desired_manifest") or {}).get("sha256") == v1_sha,
            "evaluated_sha_equals_v1": rec.get("evaluated_sha256") == v1_sha,
            "last_error_code": rec.get("last_error_code"),
        }
        RESULTS["A_effective"] = {
            "status": effective.status_code,
            "sha": eff_data.get("sha256"),
            "body_equals_v1": eff_data.get("body") == v1_body,
            "provider_model": (eff_data.get("body") or {}).get("provider", {}).get("model"),
            "max_model_calls": (eff_data.get("body") or {}).get("runner", {}).get("max_model_calls"),
            "sha_matches_v1": eff_data.get("sha256") == v1_sha,
            "layers": [(l.get("scope_type"), l.get("version_id")) for l in eff_data.get("layers") or []],
        }

        # CONFIG_FETCH（Runtime 拉取路径）+ Runtime 落盘
        from console.control import handlers as control_handlers
        from shared.protocols.envelope import Envelope, EnvelopeType

        with factory() as db:
            env = Envelope(type=EnvelopeType.CONFIG_FETCH, payload={})
            ack = control_handlers._handle_config_fetch(
                db, device_type="runtime", device_id=runtime_a, envelope=env, settings=settings
            )
            fetch_result = dict(ack.payload.get("result") or {})
            db.commit()
        RESULTS["A_config_fetch"] = {
            "version_id": fetch_result.get("version_id"),
            "sha256": fetch_result.get("sha256"),
            "version_sha256": fetch_result.get("version_sha256"),
            "body_equals_v1": fetch_result.get("body") == v1_body,
            "sha_matches_v1": fetch_result.get("sha256") == v1_sha,
        }

        from runtime.config_store import RuntimeStateStore

        store_dir = workdir / "runtime_state"
        store = RuntimeStateStore(store_dir)
        store.apply_config(
            version_id=fetch_result.get("version_id"),
            version_no=fetch_result.get("version_no") or 1,
            sha256=fetch_result.get("sha256") or "",
            body=fetch_result.get("body") or {},
            change_class=fetch_result.get("change_class") or "component_restart",
        )
        on_disk = json.loads((store_dir / "config.json").read_text(encoding="utf-8"))
        RESULTS["A_runtime_disk"] = {
            "applied_version": (on_disk.get("applied") or {}).get("version_id"),
            "applied_sha": (on_disk.get("applied") or {}).get("sha256"),
            "body_equals_v1": (on_disk.get("applied") or {}).get("body") == v1_body,
            "provider_model": ((on_disk.get("applied") or {}).get("body") or {}).get("provider", {}).get("model"),
            "sha_matches_v1": (on_disk.get("applied") or {}).get("sha256") == v1_sha,
            "last_good_version": (on_disk.get("last_good") or {}).get("version_id"),
        }

        # ---------------- B. DEF-003 last_good 主动探测 ----------------
        provider_health.clear_cache()
        runtime_b = new_runtime("rv2-def003")
        good_body = body(max_model_calls=2)
        good_body["provider"] = {**good_body["provider"], "base_url": provider_url, "model": "mock-small"}
        template_b, b_v1 = publish(runtime_b, None, good_body, "rv2-tpl-b")
        RESULTS["B_apply_good"] = heartbeat(runtime_b, b_v1, b_v1)
        B_dirs = client.get(f"/api/v1/config-versions/{b_v1}")
        bad_body_b = bad_body(provider_port)
        _, b_v4 = publish(runtime_b, template_b, bad_body_b, "v4-unreachable")
        RESULTS["B_apply_bad"] = heartbeat(runtime_b, b_v4, b_v4)
        state_b = client.get(f"/api/v1/runtimes/{runtime_b}/state").json()["data"]
        B_rec = state_b.get("reconcile") or {}
        RESULTS["B_state"] = {
            "applied": state_b.get("applied_version_id"),
            "last_good": state_b.get("last_good_version_id"),
            "expected_last_good": b_v1,
            "last_good_kept": state_b.get("last_good_version_id") == b_v1,
            "last_error_code": B_rec.get("last_error_code"),
            "reconcile": B_rec.get("reconcile_status"),
            "has_drift": B_rec.get("has_drift"),
            "desired_manifest_sha": (B_rec.get("desired_manifest") or {}).get("sha256"),
            "bad_version_sha": version_row(b_v4)["body_sha256"],
        }
        # 探测关闭后的对照（显式开关）：坏版本会被提升 → 证明前面的拒绝来自探测
        os.environ["FA_LAST_GOOD_PROBE"] = "0"
        provider_health.clear_cache()
        runtime_c = new_runtime("rv2-def003-off")
        c_good = body(max_model_calls=2)
        c_good["provider"] = {**c_good["provider"], "base_url": provider_url, "model": "mock-small"}
        template_c, c_v1 = publish(runtime_c, None, c_good, "rv2-tpl-c")
        heartbeat(runtime_c, c_v1, c_v1)
        _, c_v4 = publish(runtime_c, template_c, bad_body(provider_port), "v4-off")
        RESULTS["B_probe_off"] = heartbeat(runtime_c, c_v4, c_v4)
        os.environ.pop("FA_LAST_GOOD_PROBE", None)
        provider_health.clear_cache()

        # 直连数据库用独立引擎（不复用 app 连接池：复审时观察到 app 池里的会话对
        # 新提交行的可见性不稳定，独立引擎可排除该干扰；产品 HTTP 路径另行验证）
        side_engine = create_db_engine(db_url)
        side_factory = create_session_factory(side_engine)

        def wait_row(model, row_id, timeout: float = 5.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                with side_factory() as db:
                    row = db.query(model).filter(model.id == row_id).one_or_none()
                if row is not None:
                    return row
                time.sleep(0.05)
            return None

        # ---------------- C. DEF-006（真实 tick 兜底）/ DEF-004 ----------------
        created = client.post(
            f"/api/v1/runtimes/{runtime_a}/tests",
            json={"level": "health", "mode": "direct", "prompt": "probe", "timeout_seconds": 1},
            headers={"Idempotency-Key": f"rv2-test-{uuid.uuid4()}"},
        )
        test_id = (created.json().get("data") or {}).get("id") if created.status_code < 400 else None
        RESULTS["C_create_test"] = {"status": created.status_code, "id": test_id}
        if test_id:
            started = time.monotonic()
            detail = None
            observed = []
            while time.monotonic() - started < 30:
                detail = client.get(f"/api/v1/tests/{test_id}").json()["data"]
                observed.append(detail.get("status"))
                if detail.get("status") in {"succeeded", "failed", "timed_out", "cancelled"}:
                    break
                time.sleep(0.2)
            RESULTS["C_sweep_tick"] = {
                "elapsed_s": round(time.monotonic() - started, 2),
                "statuses_seen": sorted(set(observed)),
                "final_status": detail.get("status"),
                "metrics_stage": (detail.get("metrics") or {}).get("stage"),
                "finished_at": bool(detail.get("finished_at")),
                "finish_reason": (detail.get("result") or {}).get("finish_reason"),
                "in_flight_now": [
                    r.get("in_flight_tasks")
                    for r in client.get("/api/v1/runtimes?page_size=50").json().get("items", [])
                    if r.get("id") == runtime_a
                ],
            }

        created2 = client.post(
            f"/api/v1/runtimes/{runtime_a}/tests",
            json={"level": "health", "mode": "direct", "prompt": "probe2", "timeout_seconds": 30},
            headers={"Idempotency-Key": f"rv2-test2-{uuid.uuid4()}"},
        )
        test2 = (created2.json().get("data") or {}).get("id") if created2.status_code < 400 else None
        if test2:
            from console.db.models import TestRun

            wait_row(TestRun, test2)
            with side_factory() as db:
                row = db.query(TestRun).filter(TestRun.id == test2).one()
                test_service.apply_progress(db, row, {"stage": "running", "model_calls": 0})
                test_service.apply_result(
                    db, row, {"status": "succeeded", "passed": True, "model_calls": 1, "tool_rounds": 0,
                              "finish_reason": "stop"}
                )
                db.commit()
            detail2 = client.get(f"/api/v1/tests/{test2}").json()["data"]
            RESULTS["C_apply_result"] = {
                "status": detail2.get("status"),
                "metrics_stage": (detail2.get("metrics") or {}).get("stage"),
                "model_calls": (detail2.get("metrics") or {}).get("model_calls"),
                "finished_at": bool(detail2.get("finished_at")),
            }

        # ---------------- D. 企微契约 / 安全 ----------------
        schema = client.get("/api/v1/channels/settings-schema")
        schema_data = schema.json().get("data") or {}
        wecom_keys = ((schema_data.get("channel_types") or {}).get("wecom") or {}).get("keys") or {}
        RESULTS["D_schema"] = {
            "status": schema.status_code,
            "keys": sorted(wecom_keys),
            "key_count": len(wecom_keys),
            "reconnect_max": (wecom_keys.get("reconnect_max_seconds") or {}).get("maximum"),
            "app_id_deprecated": (wecom_keys.get("app_id") or {}).get("deprecated"),
        }

        secret = client.post("/api/v1/secrets", json={"name": f"rv2-wecom-{uuid.uuid4().hex[:6]}", "value": "rv2-plaintext-secret-value"})
        secret_id = (secret.json().get("data") or {}).get("id")

        def create_channel(name: str, settings: dict, secret_ref: str | None = None):
            response = client.post(
                "/api/v1/channels",
                json={"name": name, "channel_type": "wecom", "settings": settings, "secret_ref_id": secret_ref},
            )
            return response

        unknown = create_channel(
            f"rv2-unknown-{uuid.uuid4().hex[:6]}",
            {"allow_from": ["a"], "max_message_length": 100, "retry_max": 3,
             "mention_required": True, "session_isolation": True},
        )
        RESULTS["D_unknown_keys"] = {
            "status": unknown.status_code,
            "code": ((unknown.json().get("error") or {}).get("code")),
            "message": ((unknown.json().get("error") or {}).get("message")),
        }

        full_settings = {
            "bot_id": "rv2-bot", "app_id": "rv2-app", "agent_id": "rv2-agent",
            "long_connection_url": "ws://127.0.0.1:8092/ws",
            "outbound_url": "http://127.0.0.1:8092/__mock/outbound",
            "secret_env": "FA_WECOM_BOT_SECRET", "allowed_users": ["zhangsan"],
            "allowed_groups": ["group-1"], "require_mention": True, "ack_message": "已收到",
            "max_segment_chars": 1200, "write_approval_required": True,
            "dedupe_ttl_seconds": 300, "reconnect_max_seconds": 15, "heartbeat_seconds": 15,
        }
        good = create_channel(f"rv2-wecom-{uuid.uuid4().hex[:6]}", full_settings, secret_id)
        RESULTS["D_create_full"] = {
            "status": good.status_code,
            "secret_configured": ((good.json().get("data") or {}).get("secret_configured")),
            "plaintext_in_response": "rv2-plaintext-secret-value" in good.text,
        }
        channel_id = (good.json().get("data") or {}).get("id")
        if channel_id:
            RESULTS["D_reconnect_31"] = create_channel(
                f"rv2-badrc-{uuid.uuid4().hex[:6]}", {**full_settings, "reconnect_max_seconds": 31}
            ).status_code
            RESULTS["D_heartbeat_1"] = create_channel(
                f"rv2-badhb-{uuid.uuid4().hex[:6]}", {**full_settings, "heartbeat_seconds": 1}
            ).status_code
            nan_resp = create_channel(
                f"rv2-nan-{uuid.uuid4().hex[:6]}", {**full_settings, "heartbeat_seconds": "nan"}
            )
            RESULTS["D_nan_heartbeat"] = {
                "status": nan_resp.status_code,
                "body": nan_resp.text[:200],
            }
            bad_scheme = create_channel(
                f"rv2-badurl-{uuid.uuid4().hex[:6]}", {**full_settings, "long_connection_url": "http://127.0.0.1/ws"}
            )
            RESULTS["D_ws_scheme"] = bad_scheme.status_code
            metadata = create_channel(
                f"rv2-meta-{uuid.uuid4().hex[:6]}", {**full_settings, "outbound_url": "http://169.254.169.254/meta"}
            )
            RESULTS["D_metadata_url"] = metadata.status_code
            patch = client.patch(f"/api/v1/channels/{channel_id}", json={"settings": {**full_settings, "reconnect_max_seconds": 31}})
            RESULTS["D_patch_reconnect_31"] = patch.status_code

        eff2 = client.get(f"/api/v1/runtimes/{runtime_a}/config:effective").json()["data"]
        channels_section = eff2.get("body", {}).get("channels") or []
        RESULTS["D_effective_channels"] = {
            "count": len(channels_section),
            "names": [c.get("name") for c in channels_section],
            "plaintext_in_body": "rv2-plaintext-secret-value" in json.dumps(eff2.get("body"), ensure_ascii=False),
            "keys": sorted((channels_section[0] or {}).keys()) if channels_section else [],
            "settings_has_secret_value": any(
                "rv2-plaintext-secret-value" in json.dumps(c.get("settings") or {}, ensure_ascii=False)
                for c in channels_section
            ),
        }

        # >16 通道：契约 maxItems=16，有无写入侧上限？
        extra = []
        for index in range(17):
            response = create_channel(f"rv2-cap-{index}-{uuid.uuid4().hex[:4]}", {"bot_id": "cap"})
            if response.status_code == 201:
                extra.append(response.json()["data"]["id"])
        RESULTS["D_channel_count"] = {"created": len(extra), "statuses": "201"}
        with factory() as db:
            outcome = config_service.validate_effective_config(db, runtime_a)
            RESULTS["D_validate_many_channels"] = {
                "valid": outcome.valid,
                "errors": outcome.errors[:3],
            }
        for cid in extra:
            client.delete(f"/api/v1/channels/{cid}")
        if channel_id:
            client.delete(f"/api/v1/channels/{channel_id}")

        # RBAC
        viewer_name = f"rv2viewer{uuid.uuid4().hex[:6]}"
        viewer = client.post(
            "/api/v1/users",
            json={"username": viewer_name, "password": "ViewerPassw0rd!2026", "roles": ["viewer"]},
        )
        RESULTS["D_create_viewer"] = viewer.status_code
        viewer_client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        login_v = viewer_client.post(
            "/api/v1/auth/login", json={"username": viewer_name, "password": "ViewerPassw0rd!2026"}
        )
        if login_v.status_code == 200:
            viewer_client.headers["X-CSRF-Token"] = login_v.json()["data"]["csrf_token"]
            RESULTS["D_viewer_read_channels"] = viewer_client.get("/api/v1/channels").status_code
            RESULTS["D_viewer_send"] = viewer_client.post(
                "/api/v1/channels/does-not-exist/send", json={"text": "x", "user_id": "u"}
            ).status_code
            RESULTS["D_viewer_create_channel"] = viewer_client.post(
                "/api/v1/channels", json={"name": f"rv2-v-{uuid.uuid4().hex[:6]}", "channel_type": "wecom"}
            ).status_code
        viewer_client.close()
        anon = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        RESULTS["D_anon_channels"] = anon.get("/api/v1/channels").status_code
        RESULTS["D_anon_schema"] = anon.get("/api/v1/channels/settings-schema").status_code
        anon.close()

        RESULTS["log_locked_lines"] = sum(
            1 for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if "database is locked" in line
        )
    finally:
        client.close()
        server.should_exit = True
        thread.join(timeout=20)
        provider_server.shutdown()
        log_file.flush()
        log_file.close()
        Path(args.out).write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")

    Path(args.out).write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULTS, ensure_ascii=False, indent=2)[:6000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
