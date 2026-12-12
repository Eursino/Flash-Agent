"""DEF-017 配置模板 CRUD 真实 HTTP 证据探针。

用法::

    .venv/bin/python scripts/probes/probe_def017_template_crud.py \
        --out docs/evidence/def017/probe_def017.json

真起 uvicorn（真实 TCP，非 in-process TestClient）+ Alembic 迁移后的真实 SQLite，
逐项记录状态码 / 错误码 / 字段回读，用于证明三个新端点的真实行为：

1. ``GET /config-templates/{id}``：详情含 body/scope；未知 id 404；范围外 403；
2. ``PATCH /config-templates/{id}``：改名/改体落库；空 payload 400；无 CSRF 403；
   存在已发布版本时改 scope → 409 ``TEMPLATE_SCOPE_LOCKED``（含已发布版本清单）；
   只有 draft 版本时改 scope → 200，且改后发布只影响新 scope 的 runtime；
3. ``DELETE /config-templates/{id}``：被版本引用 → 409 ``TEMPLATE_IN_USE`` + 清单；
   未引用 → 204，随后 GET 404；未知 id 404；
4. 权限：group-scope 的 config_editor 不能编辑范围外模板、不能把模板挪出本范围。

本脚本不做断言（便于对任意 commit 复跑对照），结果全部落到 JSON。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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
EDITOR_PASSWORD = "GroupEditorPassw0rd!2026"
ORIGIN = "http://localhost:5173"
MIN_BODY = {"schema_version": "1.0"}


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

    from alembic import command
    from alembic.config import Config

    from console.config import Settings
    from console.db.bootstrap import bootstrap
    from console.db.models import Role, Runtime, RuntimeGroup, RuntimeGroupMember, User, UserRole
    from console.main import create_app
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode

    workdir = Path(tempfile.mkdtemp(prefix="fa-def017-probe-"))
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
        login_rate_limit_max=20,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        db_fs_guard_enabled=False,
    )
    app = create_app(settings)
    now = "2026-01-01T00:00:00Z"
    with app.state.session_factory() as db:
        bootstrap(db, admin_username="admin", admin_password=ADMIN_PASSWORD)
        editor_role = db.query(Role).filter(Role.code == RoleCode.CONFIG_EDITOR.value).one()
        db.add(User(
            id="user-def017-editor", username="def017editor", display_name="def017editor",
            password_hash=hash_password(EDITOR_PASSWORD), status="active",
            created_at=now, updated_at=now,
        ))
        db.flush()
        # 只授 runtime_group=g-a 范围（无全局 grant）
        db.add(UserRole(user_id="user-def017-editor", role_id=editor_role.id,
                        scope_type="runtime_group", scope_id="g-a"))
        for gid in ("g-a", "g-b"):
            db.add(RuntimeGroup(id=gid, name=gid, description="", created_at=now))
        for rid, gid in (("rt-a", "g-a"), ("rt-b", "g-b"), ("rt-probe-old", None),
                         ("rt-probe-new", None)):
            db.add(Runtime(
                id=rid, node_id=None, name=rid, status="online", runtime_version="0.1.0",
                protocol_version="1.0", capabilities_json="[]", created_at=now, updated_at=now,
            ))
            if gid:
                db.add(RuntimeGroupMember(group_id=gid, runtime_id=rid))
        db.commit()

    report: dict[str, Any] = {"root": str(root), "cases": {}}
    server = Server(app)
    server.start()
    try:
        with httpx.Client(base_url=server.url, timeout=30) as client:
            login = client.post("/api/v1/auth/login",
                                json={"username": "admin", "password": ADMIN_PASSWORD},
                                headers={"Origin": ORIGIN})
            csrf = login.json()["data"]["csrf_token"]
            admin = {"X-CSRF-Token": csrf, "Origin": ORIGIN}
            report["login_status"] = login.status_code

            def record(name: str, response: httpx.Response, **extra: Any) -> None:
                entry: dict[str, Any] = {"status": response.status_code}
                try:
                    payload = response.json()
                except Exception:  # noqa: BLE001 - 204 无 body
                    payload = None
                if isinstance(payload, dict) and "error" in payload:
                    entry["error_code"] = payload["error"]["code"]
                    entry["error_message"] = payload["error"]["message"]
                    entry["error_details"] = payload["error"].get("details")
                elif isinstance(payload, dict) and "data" in payload:
                    entry["data"] = payload["data"]
                entry.update(extra)
                report["cases"][name] = entry

            # --- 1. 详情 ---
            created = client.post("/api/v1/config-templates",
                                  json={"name": "probe-global", "scope_type": "global",
                                        "body": {"schema_version": "1.0",
                                                 "runner": {"max_tool_rounds": 3}}},
                                  headers=admin)
            record("create_global", created)
            tpl_id = created.json()["data"]["id"]

            detail = client.get(f"/api/v1/config-templates/{tpl_id}")
            record("get_detail", detail, has_body=detail.json()["data"]["body"],
                   scope=[detail.json()["data"]["scope_type"],
                          detail.json()["data"]["scope_id"]])
            record("get_unknown", client.get("/api/v1/config-templates/does-not-exist"))

            # --- 2. 编辑 ---
            patched = client.patch(
                f"/api/v1/config-templates/{tpl_id}",
                json={"name": "probe-global-renamed",
                      "body": {"schema_version": "1.0", "runner": {"max_model_calls": 9}}},
                headers=admin,
            )
            record("patch_name_body", patched)
            record("get_after_patch", client.get(f"/api/v1/config-templates/{tpl_id}"))
            before_noop = client.get(
                f"/api/v1/config-templates/{tpl_id}"
            ).json()["data"]["updated_at"]
            same = client.patch(f"/api/v1/config-templates/{tpl_id}",
                                json={"name": "probe-global-renamed"}, headers=admin)
            record("patch_noop", same, updated_at={
                "before": before_noop, "after": same.json()["data"]["updated_at"],
            })
            record("patch_empty", client.patch(f"/api/v1/config-templates/{tpl_id}", json={},
                                               headers=admin))
            record("patch_without_csrf", client.patch(
                f"/api/v1/config-templates/{tpl_id}", json={"name": "x"}))
            record("patch_unknown", client.patch("/api/v1/config-templates/nope",
                                                 json={"name": "x"}, headers=admin))
            record("patch_invalid_scope", client.patch(
                f"/api/v1/config-templates/{tpl_id}",
                json={"scope_type": "runtime", "scope_id": ""}, headers=admin))

            # --- scope 变更：只有 draft 时允许 ---
            draft_tpl = client.post("/api/v1/config-templates",
                                    json={"name": "probe-scope-draft",
                                          "scope_type": "runtime", "scope_id": "rt-probe-old",
                                          "body": MIN_BODY}, headers=admin).json()["data"]
            draft_version = client.post("/api/v1/config-versions",
                                        json={"template_id": draft_tpl["id"],
                                              "body": MIN_BODY, "change_summary": "draft"},
                                        headers=admin).json()["data"]
            moved = client.patch(f"/api/v1/config-templates/{draft_tpl['id']}",
                                 json={"scope_type": "runtime", "scope_id": "rt-probe-new"},
                                 headers=admin)
            record("patch_scope_with_draft_only", moved, draft_version_id=draft_version["id"])
            new_version = client.post("/api/v1/config-versions",
                                      json={"template_id": draft_tpl["id"], "body": MIN_BODY,
                                            "change_summary": "after move"},
                                      headers=admin).json()["data"]
            client.post(f"/api/v1/config-versions/{new_version['id']}/validate", headers=admin)
            published = client.post(f"/api/v1/config-versions/{new_version['id']}/publish",
                                    headers=admin)
            record("publish_after_scope_move", published,
                   affected=published.json()["data"]["affected_runtime_ids"])

            # --- scope 变更：有已发布版本时禁止 ---
            locked_tpl = client.post("/api/v1/config-templates",
                                     json={"name": "probe-scope-locked",
                                           "scope_type": "runtime", "scope_id": "rt-a",
                                           "body": MIN_BODY}, headers=admin).json()["data"]
            locked_version = client.post("/api/v1/config-versions",
                                         json={"template_id": locked_tpl["id"],
                                               "body": MIN_BODY, "change_summary": "v1"},
                                         headers=admin).json()["data"]
            client.post(f"/api/v1/config-versions/{locked_version['id']}/validate",
                        headers=admin)
            client.post(f"/api/v1/config-versions/{locked_version['id']}/publish",
                        headers=admin)
            record("patch_scope_locked", client.patch(
                f"/api/v1/config-templates/{locked_tpl['id']}",
                json={"scope_type": "runtime", "scope_id": "rt-b"}, headers=admin))
            record("patch_rename_after_publish_is_ok", client.patch(
                f"/api/v1/config-templates/{locked_tpl['id']}",
                json={"name": "probe-scope-locked-2"}, headers=admin))

            # --- 3. 删除 ---
            record("delete_in_use", client.delete(
                f"/api/v1/config-templates/{locked_tpl['id']}", headers=admin))
            record("delete_unknown", client.delete("/api/v1/config-templates/nope",
                                                   headers=admin))
            fresh = client.post("/api/v1/config-templates",
                                json={"name": "probe-unused", "scope_type": "global",
                                      "body": MIN_BODY}, headers=admin).json()["data"]
            record("delete_unused", client.delete(f"/api/v1/config-templates/{fresh['id']}",
                                                  headers=admin))
            record("get_after_delete", client.get(f"/api/v1/config-templates/{fresh['id']}"))

            # --- 4. 权限：group-scope config_editor ---
            mine = client.post("/api/v1/config-templates",
                               json={"name": "probe-group-a", "scope_type": "runtime_group",
                                     "scope_id": "g-a", "body": MIN_BODY},
                               headers=admin).json()["data"]
            theirs = client.post("/api/v1/config-templates",
                                 json={"name": "probe-group-b", "scope_type": "runtime_group",
                                       "scope_id": "g-b", "body": MIN_BODY},
                                 headers=admin).json()["data"]
            client.cookies.clear()
            editor_login = client.post("/api/v1/auth/login",
                                       json={"username": "def017editor",
                                             "password": EDITOR_PASSWORD},
                                       headers={"Origin": ORIGIN})
            editor = {"X-CSRF-Token": editor_login.json()["data"]["csrf_token"],
                      "Origin": ORIGIN}
            record("editor_patch_own_scope", client.patch(
                f"/api/v1/config-templates/{mine['id']}", json={"name": "probe-group-a-2"},
                headers=editor))
            record("editor_move_out_of_scope", client.patch(
                f"/api/v1/config-templates/{mine['id']}",
                json={"scope_type": "runtime_group", "scope_id": "g-b"}, headers=editor))
            record("editor_patch_other_scope", client.patch(
                f"/api/v1/config-templates/{theirs['id']}", json={"name": "hijack"},
                headers=editor))
            record("editor_delete_other_scope", client.delete(
                f"/api/v1/config-templates/{theirs['id']}", headers=editor))
            record("editor_get_other_scope", client.get(
                f"/api/v1/config-templates/{theirs['id']}"))

            # --- 5. 契约 ---
            spec = client.get("/openapi.json").json()
            item = spec["paths"]["/api/v1/config-templates/{template_id}"]
            report["openapi"] = {
                "total_paths": len(spec["paths"]),
                "template_item_methods": sorted(item.keys()),
                "patch_request_schema": item["patch"]["requestBody"]["content"][
                    "application/json"]["schema"],
                "delete_responses": sorted(item["delete"]["responses"].keys()),
            }
    finally:
        server.stop()

    # 探针自清：临时库/备份目录用后即清（证据已落到 --out 的 JSON）
    shutil.rmtree(workdir, ignore_errors=True)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out}")
    summary = {
        name: (entry["status"], entry.get("error_code")) for name, entry in report["cases"].items()
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(report.get("openapi", {}), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
