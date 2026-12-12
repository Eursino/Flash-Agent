"""Reviewer-independent probe for DEF-016 GET /secrets/{id}/referrers.

Written from scratch for code review (does NOT import or run the implementer's
tests/probes). Real chain: alembic migrations -> create_app -> TestClient ->
real RBAC/login/CSRF -> real service layer -> real SQLite rows.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="rev-def016-"))
os.environ["FA_MASTER_KEY"] = "reviewer-master-key-32-characters-ok!"
os.environ["FA_LAST_GOOD_PROBE"] = "0"

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

DB_URL = f"sqlite:///{tmp/'console.db'}"
cfg = Config(str(ROOT / "alembic.ini"))
cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
cfg.set_main_option("sqlalchemy.url", DB_URL)
command.upgrade(cfg, "head")

from console.config import Settings  # noqa: E402
from console.db.bootstrap import bootstrap  # noqa: E402
from console.security.passwords import hash_password  # noqa: E402
from console.main import create_app  # noqa: E402
from shared.protocols.roles import RoleCode  # noqa: E402

ORIGIN = "http://localhost:5173"
ADMIN_PW = "RevAdminPassw0rd!2026"
VIEWER_PW = "RevViewerPassw0rd!2026"

FAILS: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(("[PASS] " if cond else "[FAIL] ") + name + (f" — {detail}" if detail != "" else ""))
    if not cond:
        FAILS.append(name)


settings = Settings(
    env="test",
    database_url=DB_URL,
    backup_dir=str(tmp / "backups"),
    session_secret="reviewer-session-secret-32-chars-min",
    session_ttl_seconds=3600,
    cookie_secure=False,
    allowed_origins=ORIGIN,
    login_rate_limit_window=60,
    login_rate_limit_max=50,
    bootstrap_admin_username="admin",
    bootstrap_admin_password=ADMIN_PW,
    db_fs_guard_enabled=False,
)
(tmp / "backups").mkdir(exist_ok=True)
app = create_app(settings)

from sqlalchemy import select  # noqa: E402
from console.db.models import Channel, McpServer, ProviderPreset, Role, User, UserRole  # noqa: E402

with app.state.session_factory() as session:
    bootstrap(session, admin_username="admin", admin_password=ADMIN_PW)
    session.commit()
    viewer_role = session.scalar(select(Role).where(Role.code == RoleCode.VIEWER.value))
    session.add(User(id="rev-viewer", username="viewer", display_name="观察者",
                     password_hash=hash_password(VIEWER_PW), status="active",
                     created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z"))
    session.flush()
    session.add(UserRole(user_id="rev-viewer", role_id=viewer_role.id,
                         scope_type="global", scope_id=""))
    session.commit()


def login(client, user, pw):
    r = client.post("/api/v1/auth/login", json={"username": user, "password": pw},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return {"X-CSRF-Token": r.json()["data"]["csrf_token"], "Origin": ORIGIN}


def mk_secret(client, headers, name, value):
    r = client.post("/api/v1/secrets", json={"name": name, "value": value}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["data"]


def add_refs(secret_id, *, provider=None, mcp=None, channel=None):
    now = "2026-01-01T00:00:00Z"
    with app.state.session_factory() as session:
        if provider:
            session.add(ProviderPreset(id=provider[0], name=provider[1],
                                       base_url="http://mock-llm:8090/v1", model_id="mock-small",
                                       provider_kind="openai_compatible", options_json="{}",
                                       secret_ref_id=secret_id, created_at=now, updated_at=now))
        if mcp:
            session.add(McpServer(id=mcp[0], name=mcp[1], transport="http",
                                  endpoint="http://mock-mcp:8091", settings_json="{}",
                                  risk_level="read_only", secret_ref_id=secret_id,
                                  created_at=now, updated_at=now))
        if channel:
            session.add(Channel(id=channel[0], name=channel[1], channel_type="wecom",
                                settings_json="{}", secret_ref_id=secret_id,
                                created_at=now, updated_at=now))
        session.commit()


with TestClient(app, base_url="http://testserver") as client:
    admin = login(client, "admin", ADMIN_PW)

    # ---- A1: channel-only reference (the human-reported defect scenario) ----
    s1 = mk_secret(client, admin, "wecom.bot.secret", "sk-plaintext-CHANNEL-777")
    add_refs(s1["id"], channel=("ch-a1", "wecom-prod-bot"))
    r = client.get(f"/api/v1/secrets/{s1['id']}/referrers", headers=admin)
    check("A1 channel-only ref: 200", r.status_code == 200, r.status_code)
    d1 = r.json()["data"]
    check("A1 channel-only ref: exactly one channel entry",
          d1["references"] == [{"resource_type": "channel", "resource_id": "ch-a1",
                                "name": "wecom-prod-bot"}] and d1["references_count"] == 1,
          d1)
    check("A1 no plaintext/ciphertext leak", "sk-plaintext-CHANNEL-777" not in r.text
          and "encrypted" not in r.text and "nonce" not in r.text, r.text[:160])

    # ---- A2: all three types + stable sort (insert in reverse name order) ----
    s2 = mk_secret(client, admin, "triple.secret", "sk-triple-888")
    add_refs(s2["id"], provider=("pp-z", "zeta-provider"), mcp=("mcp-a", "alpha-mcp"),
             channel=("ch-m", "mike-bot"))
    add_refs(s2["id"], provider=("pp-a", "alpha-provider"))
    d2 = client.get(f"/api/v1/secrets/{s2['id']}/referrers", headers=admin).json()["data"]
    order = [(x["resource_type"], x["name"]) for x in d2["references"]]
    check("A2 three types all reported, provider->mcp->channel then name",
          order == [("provider", "alpha-provider"), ("provider", "zeta-provider"),
                    ("mcp", "alpha-mcp"), ("channel", "mike-bot")] and d2["references_count"] == 4,
          order)

    # ---- A3: delete guard is same-source ----
    denied = client.delete(f"/api/v1/secrets/{s2['id']}", headers=admin)
    err = denied.json().get("error", {})
    q = {(x["resource_type"], x["resource_id"], x["name"]) for x in d2["references"]}
    g = {(x["resource_type"], x["resource_id"], x["name"])
         for x in err.get("details", {}).get("references", [])}
    check("A3 delete blocked 409 SECRET_IN_USE", denied.status_code == 409
          and err.get("code") == "SECRET_IN_USE", (denied.status_code, err.get("code")))
    check("A3 query list == guard list (same source)", q == g, (sorted(q), sorted(g)))

    # ---- A4: empty means safe delete ----
    s3 = mk_secret(client, admin, "free.secret", "sk-free-999")
    d3 = client.get(f"/api/v1/secrets/{s3['id']}/referrers", headers=admin).json()["data"]
    check("A4 empty list + count 0", d3["references"] == [] and d3["references_count"] == 0, d3)
    check("A4 empty list => delete really works",
          client.delete(f"/api/v1/secrets/{s3['id']}", headers=admin).status_code == 204)

    # ---- A5: 404 unknown, and no empty-list masquerade ----
    r404 = client.get("/api/v1/secrets/nope-does-not-exist/referrers", headers=admin)
    check("A5 unknown secret 404 SECRET_NOT_FOUND", r404.status_code == 404
          and r404.json().get("error", {}).get("code") == "SECRET_NOT_FOUND",
          (r404.status_code, r404.text[:120]))

    # ---- A6: deleted secret is 404 too (no ghost rows) ----
    r404b = client.get(f"/api/v1/secrets/{s3['id']}/referrers", headers=admin)
    check("A6 deleted secret 404", r404b.status_code == 404, r404b.status_code)

    # ---- A7: permission matrix ----
    viewer = login(client, "viewer", VIEWER_PW)
    rv = client.get(f"/api/v1/secrets/{s1['id']}/referrers", headers=viewer)
    check("A7 viewer 403 FORBIDDEN", rv.status_code == 403
          and rv.json().get("error", {}).get("code") == "FORBIDDEN", rv.status_code)
    client.cookies.clear()
    ra = client.get(f"/api/v1/secrets/{s1['id']}/referrers")
    check("A7 anonymous 401", ra.status_code == 401, ra.status_code)
    check("A7 anonymous body has no reference data", "wecom-prod-bot" not in ra.text)

    # ---- A8: list endpoint unaffected / no new GET /secrets/{id} collision ----
    admin = login(client, "admin", ADMIN_PW)
    lst = client.get("/api/v1/secrets", headers=admin)
    check("A8 GET /secrets still 200 with page envelope",
          lst.status_code == 200 and "items" in lst.json(), lst.status_code)

    # ---- A9: 404 precedence vs permission (viewer on missing secret) ----
    client.cookies.clear()
    viewer = login(client, "viewer", VIEWER_PW)
    rpv = client.get("/api/v1/secrets/nope/referrers", headers=viewer)
    check("A9 viewer on unknown id still 403 (no existence oracle)",
          rpv.status_code == 403, rpv.status_code)

print("\n== SUMMARY ==")
print(json.dumps({"checks": len(FAILS) == 0, "failures": FAILS, "tmp": str(tmp)}))
raise SystemExit(0 if not FAILS else 1)
