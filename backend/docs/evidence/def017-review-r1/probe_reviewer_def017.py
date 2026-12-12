"""DEF-017 独立审查探针（reviewer 自建，不采信实现方探针）。

真实 Alembic 迁移库 + 真实 create_app + 真实 RBAC + 真实 HTTP（TestClient）：
覆盖 GET/PATCH/DELETE 落库、权限、CSRF、409 引用清单如实、scope 锁定、
审计落库，以及发布链路非回归（发布→生效）。

输出：JSON 结果（每项 PASS/FAIL + 证据）。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

ORIGIN = "http://localhost:5173"
RESULTS: list[dict] = []


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def record(name: str, ok: bool, evidence) -> None:
    RESULTS.append({"case": name, "result": "PASS" if ok else "FAIL", "evidence": evidence})


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="rv-def017-"))
    db_url = f"sqlite:///{tmp / 'console.db'}"
    from alembic import command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=str(tmp / "backups"),
        session_secret="review-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=100,
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPassw0rd!2026",
        db_fs_guard_enabled=False,
    )
    (tmp / "backups").mkdir(parents=True, exist_ok=True)
    app = create_app(settings)
    factory = app.state.session_factory

    # ---- seed users/roles -------------------------------------------------
    from console.db.bootstrap import bootstrap
    from console.db.models import Role, Runtime, RuntimeGroup, RuntimeGroupMember, User, UserRole
    from console.security.passwords import hash_password
    from sqlalchemy import select

    G1, G2 = f"grp-{uuid.uuid4().hex[:6]}", f"grp-{uuid.uuid4().hex[:6]}"
    R1, R2, R3 = (f"rt-{uuid.uuid4().hex[:6]}" for _ in range(3))
    with factory() as db:
        bootstrap(db, admin_username="admin", admin_password="AdminPassw0rd!2026")
        db.flush()
        for gid in (G1, G2):
            db.add(RuntimeGroup(id=gid, name=gid, description="", created_at=now()))
        db.flush()
        for rid in (R1, R2, R3):
            db.add(Runtime(id=rid, node_id=None, name=rid, status="online",
                           runtime_version="0.1.0", protocol_version="1.0",
                           capabilities_json="[]", created_at=now(), updated_at=now()))
        db.flush()
        db.add(RuntimeGroupMember(group_id=G1, runtime_id=R1))
        db.add(RuntimeGroupMember(group_id=G1, runtime_id=R2))
        db.add(RuntimeGroupMember(group_id=G2, runtime_id=R3))

        def mk_user(uid, username, role_code, scope_type, scope_id):
            role = db.scalar(select(Role).where(Role.code == role_code))
            db.add(User(id=uid, username=username, display_name=username,
                        password_hash=hash_password("Passw0rd!2026"), status="active",
                        created_at=now(), updated_at=now()))
            db.flush()
            db.add(UserRole(user_id=uid, role_id=role.id, scope_type=scope_type, scope_id=scope_id))

        mk_user("u-viewer", "rv_viewer", "viewer", "global", "")
        mk_user("u-edgrp", "rv_edgrp", "config_editor", "runtime_group", G1)
        mk_user("u-edrt", "rv_edrt", "config_editor", "runtime", R2)
        mk_user("u-edg2", "rv_edg2", "config_editor", "runtime_group", G2)
        db.commit()

    from fastapi.testclient import TestClient

    def new_client(username: str | None, password: str = "Passw0rd!2026"):
        client = TestClient(app, base_url="http://testserver")
        if username is None:
            return client, {}
        resp = client.post("/api/v1/auth/login", json={"username": username, "password": password},
                           headers={"Origin": ORIGIN})
        assert resp.status_code == 200, resp.text
        csrf = resp.json()["data"]["csrf_token"]
        return client, {"X-CSRF-Token": csrf, "Origin": ORIGIN}

    admin, admin_h = new_client("admin", "AdminPassw0rd!2026")
    with factory() as db:
        admin_uid = db.scalar(select(User.id).where(User.username == "admin"))
    viewer, viewer_h = new_client("rv_viewer")
    edgrp, edgrp_h = new_client("rv_edgrp")
    edrt, edrt_h = new_client("rv_edrt")
    edg2, edg2_h = new_client("rv_edg2")
    anon = TestClient(app, base_url="http://testserver")

    BODY = {"schema_version": "1.0", "provider": {"base_url": "http://mock-llm:8090"}}

    def create_tpl(name, scope_type="global", scope_id="", body=None):
        r = admin.post("/api/v1/config-templates",
                       json={"name": name, "scope_type": scope_type, "scope_id": scope_id,
                             "body": body if body is not None else BODY},
                       headers=admin_h)
        assert r.status_code == 201, r.text
        return r.json()["data"]

    def create_version(tpl_id, body=None):
        r = admin.post("/api/v1/config-versions",
                       json={"template_id": tpl_id, "body": body if body is not None else BODY,
                             "change_summary": "rv"}, headers=admin_h)
        assert r.status_code == 201, r.text
        return r.json()["data"]

    def validate_publish(version_id):
        v = admin.post(f"/api/v1/config-versions/{version_id}/validate", headers=admin_h)
        assert v.status_code == 200 and v.json()["data"]["valid"], v.text
        p = admin.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_h)
        assert p.status_code == 200, p.text
        return p.json()["data"]

    def err_code(resp):
        try:
            return resp.json().get("error", {}).get("code")
        except Exception:  # noqa: BLE001
            return None

    def err_details(resp):
        try:
            return resp.json().get("error", {}).get("details", {})
        except Exception:  # noqa: BLE001
            return {}

    # =====================================================================
    # 1. 未认证 / 权限
    # =====================================================================
    t_global = create_tpl(f"rv-global-{uuid.uuid4().hex[:6]}")
    t_referenced = create_tpl(f"rv-ref-{uuid.uuid4().hex[:6]}", "runtime", R1)
    v_ref = create_version(t_referenced["id"])
    pub = validate_publish(v_ref["id"])
    record("published_version_affects_R1_only", pub["affected_runtime_ids"] == [R1], pub)

    r = anon.get(f"/api/v1/config-templates/{t_global['id']}")
    record("unauth_get_401", r.status_code == 401 and err_code(r) == "UNAUTHENTICATED",
           [r.status_code, err_code(r)])
    r = anon.patch(f"/api/v1/config-templates/{t_global['id']}", json={"name": "x"},
                   headers={"Origin": ORIGIN})
    record("unauth_patch_401", r.status_code == 401, [r.status_code, err_code(r)])
    r = anon.delete(f"/api/v1/config-templates/{t_global['id']}", headers={"Origin": ORIGIN})
    record("unauth_delete_401", r.status_code == 401, [r.status_code, err_code(r)])

    r = viewer.get(f"/api/v1/config-templates/{t_global['id']}")
    record("viewer_get_detail_403", r.status_code == 403, [r.status_code, err_code(r)])
    r = viewer.patch(f"/api/v1/config-templates/{t_global['id']}", json={"name": "zz"},
                     headers=viewer_h)
    record("viewer_patch_403", r.status_code == 403, [r.status_code, err_code(r)])
    r = viewer.delete(f"/api/v1/config-templates/{t_global['id']}", headers=viewer_h)
    record("viewer_delete_403", r.status_code == 403, [r.status_code, err_code(r)])

    # CSRF：同一 admin 会话，去掉 X-CSRF-Token
    r = admin.patch(f"/api/v1/config-templates/{t_global['id']}", json={"name": "zz"},
                    headers={"Origin": ORIGIN})
    record("patch_without_csrf_403", r.status_code == 403 and err_code(r) == "CSRF_INVALID",
           [r.status_code, err_code(r)])
    r = admin.delete(f"/api/v1/config-templates/{t_global['id']}", headers={"Origin": ORIGIN})
    record("delete_without_csrf_403", r.status_code == 403 and err_code(r) == "CSRF_INVALID",
           [r.status_code, err_code(r)])
    r = admin.patch(f"/api/v1/config-templates/{t_global['id']}", json={"name": "zz"},
                    headers={"X-CSRF-Token": admin_h["X-CSRF-Token"],
                             "Origin": "http://evil.example"})
    record("patch_bad_origin_403", r.status_code == 403 and err_code(r) == "ORIGIN_NOT_ALLOWED",
           [r.status_code, err_code(r)])

    # =====================================================================
    # 2. GET 详情 / 404
    # =====================================================================
    r = admin.get(f"/api/v1/config-templates/{t_referenced['id']}")
    d = r.json().get("data", {}) if r.status_code == 200 else {}
    record("get_detail_body_scope",
           r.status_code == 200 and d.get("body") == BODY
           and (d.get("scope_type"), d.get("scope_id")) == ("runtime", R1), d)
    r = admin.get(f"/api/v1/config-templates/{uuid.uuid4()}")
    record("get_unknown_404", r.status_code == 404 and err_code(r) == "TEMPLATE_NOT_FOUND",
           [r.status_code, err_code(r)])
    r = admin.patch(f"/api/v1/config-templates/{uuid.uuid4()}", json={"name": "x"}, headers=admin_h)
    record("patch_unknown_404", r.status_code == 404, [r.status_code, err_code(r)])
    r = admin.delete(f"/api/v1/config-templates/{uuid.uuid4()}", headers=admin_h)
    record("delete_unknown_404", r.status_code == 404, [r.status_code, err_code(r)])

    # =====================================================================
    # 3. PATCH 生效 + 审计落库
    # =====================================================================
    t_edit = create_tpl(f"rv-edit-{uuid.uuid4().hex[:6]}")
    before_detail = admin.get(f"/api/v1/config-templates/{t_edit['id']}").json()["data"]
    new_body = {"schema_version": "1.0", "provider": {"base_url": "http://mock-llm:8091"},
                "limits": {"max_tokens": 512}}
    new_name = f"rv-renamed-{uuid.uuid4().hex[:6]}"
    r = admin.patch(f"/api/v1/config-templates/{t_edit['id']}",
                    json={"name": new_name, "body": new_body}, headers=admin_h)
    after_detail = r.json().get("data", {}) if r.status_code == 200 else {}
    record("patch_name_body_200_persisted",
           r.status_code == 200 and after_detail.get("name") == new_name
           and after_detail.get("body") == new_body
           and after_detail.get("updated_at") != before_detail.get("updated_at"),
           {"status": r.status_code, "after": after_detail})
    reread = admin.get(f"/api/v1/config-templates/{t_edit['id']}").json()["data"]
    record("patch_re_get_matches", reread == after_detail, reread)

    aud = admin.get("/api/v1/audit-events", params={"action": "config.template.update",
                                                    "page_size": 100})
    rows = aud.json().get("items", []) if aud.status_code == 200 else []
    mine = [x for x in rows if x.get("target_id") == t_edit["id"]]
    ok_audit = (
        len(mine) == 1
        and mine[0]["outcome"] == "success"
        and mine[0]["actor_id"] == admin_uid
        and set(mine[0].get("detail", {}).get("changed_fields", [])) == {"name", "body"}
        and mine[0].get("before_sha256")
        and mine[0].get("after_sha256")
        and mine[0]["before_sha256"] != mine[0]["after_sha256"]
    )
    record("patch_audit_persisted_with_before_after", ok_audit, {"count": len(mine),
                                                                 "row": mine[:1]})

    # 审计摘要不得含 body 明文
    raw = json.dumps(mine, ensure_ascii=False)
    record("audit_no_body_plaintext", "mock-llm:8091" not in raw and "body_json" not in raw,
           "detail 只含摘要哈希/字段名")

    # no-op：不改 updated_at、不新增审计
    n_before = len([x for x in admin.get("/api/v1/audit-events",
                                         params={"action": "config.template.update",
                                                 "page_size": 100}).json().get("items", [])
                    if x["target_id"] == t_edit["id"]])
    r = admin.patch(f"/api/v1/config-templates/{t_edit['id']}", json={"name": new_name},
                    headers=admin_h)
    same = admin.get(f"/api/v1/config-templates/{t_edit['id']}").json()["data"]
    n_after = len([x for x in admin.get("/api/v1/audit-events",
                                        params={"action": "config.template.update",
                                                "page_size": 100}).json().get("items", [])
                   if x["target_id"] == t_edit["id"]])
    record("patch_noop_no_audit_no_touch",
           r.status_code == 200 and same["updated_at"] == after_detail["updated_at"]
           and n_after == n_before, {"status": r.status_code, "audit_before": n_before,
                                     "audit_after": n_after})

    # EMPTY_PATCH / INVALID_SCOPE / TEMPLATE_EXISTS
    r = admin.patch(f"/api/v1/config-templates/{t_edit['id']}", json={}, headers=admin_h)
    record("patch_empty_400", r.status_code == 400 and err_code(r) == "EMPTY_PATCH",
           [r.status_code, err_code(r)])
    r = admin.patch(f"/api/v1/config-templates/{t_edit['id']}",
                    json={"body": None}, headers=admin_h)
    record("patch_all_null_400", r.status_code == 400 and err_code(r) == "EMPTY_PATCH",
           [r.status_code, err_code(r)])
    r = admin.patch(f"/api/v1/config-templates/{t_global['id']}",
                    json={"scope_type": "runtime"}, headers=admin_h)
    record("patch_to_runtime_without_scope_id_400",
           r.status_code == 400 and err_code(r) == "INVALID_SCOPE", [r.status_code, err_code(r)])
    r = admin.patch(f"/api/v1/config-templates/{t_global['id']}",
                    json={"scope_type": "global", "scope_id": G1}, headers=admin_h)
    record("patch_global_with_scope_id_400",
           r.status_code == 400 and err_code(r) == "INVALID_SCOPE", [r.status_code, err_code(r)])

    t_dup = create_tpl(f"rv-dup-{uuid.uuid4().hex[:6]}")
    r = admin.patch(f"/api/v1/config-templates/{t_dup['id']}",
                    json={"name": new_name}, headers=admin_h)  # 与 t_edit 同 scope(global) 同名
    record("patch_rename_conflict_409", r.status_code == 409 and err_code(r) == "TEMPLATE_EXISTS",
           [r.status_code, err_code(r)])
    r = admin.patch(f"/api/v1/config-templates/{t_dup['id']}",
                    json={"name": t_dup["name"]}, headers=admin_h)
    record("patch_self_name_noop_200", r.status_code == 200, [r.status_code, err_code(r)])

    # =====================================================================
    # 4. scope 锁定（已有已发布版本）
    # =====================================================================
    r = admin.patch(f"/api/v1/config-templates/{t_referenced['id']}",
                    json={"scope_type": "runtime_group", "scope_id": G1}, headers=admin_h)
    det = err_details(r)
    vlist = det.get("published_versions", [])
    with factory() as db:
        from console.db.models import ConfigVersion
        rows2 = db.scalars(select(ConfigVersion).where(
            ConfigVersion.template_id == t_referenced["id"])).all()
        published_rows = [(x.id, x.version_no, x.status) for x in rows2 if x.status == "published"]
    record("patch_scope_locked_409_with_accurate_list",
           r.status_code == 409 and err_code(r) == "TEMPLATE_SCOPE_LOCKED"
           and det.get("published_versions_count") == len(published_rows)
           and sorted((x["version_id"], x["version_no"], x["status"]) for x in vlist)
           == sorted(published_rows)
           and det.get("current_scope") == {"scope_type": "runtime", "scope_id": R1}
           and det.get("requested_scope") == {"scope_type": "runtime_group", "scope_id": G1},
           {"status": r.status_code, "code": err_code(r), "details": det,
            "db_published": published_rows})
    r = admin.patch(f"/api/v1/config-templates/{t_referenced['id']}",
                    json={"name": f"rv-ref-renamed-{uuid.uuid4().hex[:4]}"}, headers=admin_h)
    record("patch_rename_after_publish_allowed", r.status_code == 200,
           [r.status_code, err_code(r)])

    # 非 scope 变更不受锁定影响：改 body 200
    locked_body = {"schema_version": "1.0", "provider": {"base_url": "http://mock-llm:8092"}}
    r = admin.patch(f"/api/v1/config-templates/{t_referenced['id']}",
                    json={"body": locked_body}, headers=admin_h)
    record("patch_body_after_publish_allowed", r.status_code == 200, [r.status_code])

    # 发布链路非回归：改模板 body 不影响已发布版本的内容/生效配置
    with factory() as db:
        from console.db.models import ConfigTemplate, ConfigVersion, Runtime
        ver = db.get(ConfigVersion, v_ref["id"])
        ver_body = json.loads(ver.body_json)
        rt = db.get(Runtime, R1)
        desired_after_patch = rt.desired_version_id
    eff = admin.get(f"/api/v1/runtimes/{R1}/config:effective")
    eff_body = eff.json()["data"]["body"] if eff.status_code == 200 else {}
    record("published_chain_unchanged_after_template_body_patch",
           ver_body == BODY and desired_after_patch == v_ref["id"]
           and eff.status_code == 200 and eff_body.get("provider") == BODY["provider"],
           {"version_body": ver_body, "desired": desired_after_patch,
            "effective_provider": eff_body.get("provider")})

    # =====================================================================
    # 5. scope 搬迁：draft 允许（发布后只影响新 scope）→ 发布→生效
    # =====================================================================
    t_move = create_tpl(f"rv-move-{uuid.uuid4().hex[:6]}", "runtime_group", G1)
    v_move = create_version(t_move["id"])
    admin.post(f"/api/v1/config-versions/{v_move['id']}/validate", headers=admin_h)
    r = admin.patch(f"/api/v1/config-templates/{t_move['id']}",
                    json={"scope_type": "runtime_group", "scope_id": G2}, headers=admin_h)
    record("patch_scope_move_with_only_validated_200", r.status_code == 200,
           [r.status_code, err_code(r)])
    pub2 = validate_publish(v_move["id"])
    d2 = admin.get(f"/api/v1/config-templates/{t_move['id']}").json()["data"]
    record("publish_after_scope_move_hits_new_scope_only",
           d2["scope_id"] == G2 and pub2["affected_runtime_ids"] == [R3],
           {"scope": d2["scope_id"], "affected": pub2["affected_runtime_ids"]})

    # 切 global 只传 scope_type → scope_id 归一为空
    t_g = create_tpl(f"rv-norm-{uuid.uuid4().hex[:6]}", "runtime", R2)
    r = admin.patch(f"/api/v1/config-templates/{t_g['id']}",
                    json={"scope_type": "global"}, headers=admin_h)
    d3 = r.json().get("data", {}) if r.status_code == 200 else {}
    record("patch_switch_to_global_normalizes_scope_id",
           r.status_code == 200 and d3.get("scope_type") == "global" and d3.get("scope_id") == "",
           {"status": r.status_code, "data": d3})

    # =====================================================================
    # 6. scoped 编辑者隔离
    # =====================================================================
    t_g1 = create_tpl(f"rv-g1-{uuid.uuid4().hex[:6]}", "runtime_group", G1)
    t_r2 = create_tpl(f"rv-r2-{uuid.uuid4().hex[:6]}", "runtime", R2)
    # R3 属于 G2，不在 editor_group(G1) 的 scope chain 内
    t_other = create_tpl(f"rv-other-{uuid.uuid4().hex[:6]}", "runtime", R3)

    r = edgrp.get(f"/api/v1/config-templates/{t_g1['id']}")
    record("editor_group_get_own_200", r.status_code == 200, [r.status_code])
    r = edgrp.patch(f"/api/v1/config-templates/{t_g1['id']}",
                    json={"body": {"schema_version": "1.0"}}, headers=edgrp_h)
    record("editor_group_patch_own_200", r.status_code == 200, [r.status_code, err_code(r)])
    r = edgrp.patch(f"/api/v1/config-templates/{t_g1['id']}",
                    json={"scope_type": "runtime_group", "scope_id": G2}, headers=edgrp_h)
    record("editor_group_move_out_of_scope_403", r.status_code == 403,
           [r.status_code, err_code(r)])
    # 正向对照：R2 是 G1 成员 → group 编辑者对 runtime(R2) 模板应可见可写
    r = edgrp.get(f"/api/v1/config-templates/{t_r2['id']}")
    record("editor_group_get_runtime_in_own_group_200", r.status_code == 200, [r.status_code])
    # 范围外（R3 ∈ G2）：GET/PATCH/DELETE 全部 403
    r = edgrp.get(f"/api/v1/config-templates/{t_other['id']}")
    record("editor_group_get_other_scope_403", r.status_code == 403, [r.status_code])
    r = edgrp.patch(f"/api/v1/config-templates/{t_other['id']}", json={"name": "q"},
                    headers=edgrp_h)
    record("editor_group_patch_other_scope_403", r.status_code == 403,
           [r.status_code, err_code(r)])
    r = edgrp.delete(f"/api/v1/config-templates/{t_other['id']}", headers=edgrp_h)
    kept = admin.get(f"/api/v1/config-templates/{t_other['id']}")
    record("editor_group_delete_other_scope_403_kept",
           r.status_code == 403 and kept.status_code == 200,
           [r.status_code, kept.status_code])
    r = edgrp.get(f"/api/v1/config-templates/{t_global['id']}")
    record("editor_group_get_global_tpl_403", r.status_code == 403, [r.status_code])

    r = edrt.patch(f"/api/v1/config-templates/{t_r2['id']}",
                   json={"body": {"schema_version": "1.0"}}, headers=edrt_h)
    record("editor_runtime_patch_own_200", r.status_code == 200, [r.status_code, err_code(r)])
    r = edrt.patch(f"/api/v1/config-templates/{t_r2['id']}",
                   json={"scope_type": "global"}, headers=edrt_h)
    record("editor_runtime_move_to_global_403", r.status_code == 403,
           [r.status_code, err_code(r)])
    r = edrt.delete(f"/api/v1/config-templates/{t_g1['id']}", headers=edrt_h)
    record("editor_runtime_delete_other_scope_403", r.status_code == 403, [r.status_code])
    r = edrt.delete(f"/api/v1/config-templates/{t_other['id']}", headers=edrt_h)
    record("editor_runtime_delete_other_runtime_403", r.status_code == 403, [r.status_code])
    # 目标 scope 跨类型复用 scope_id 的语义（记录实际行为）
    t_r2b = create_tpl(f"rv-r2b-{uuid.uuid4().hex[:6]}", "runtime", R2)
    create_version(t_r2b["id"])  # 仅 draft，未被 scope 锁
    r = admin.patch(f"/api/v1/config-templates/{t_r2b['id']}",
                    json={"scope_type": "runtime_group"}, headers=admin_h)  # 故意漏 scope_id
    d4 = r.json().get("data", {}) if r.status_code == 200 else {}
    record("scope_type_change_reuses_scope_id(observed)",
           True, {"status": r.status_code, "code": err_code(r), "data": d4})
    # 影响取证：scope_id 被跨类型复用后，模板落到不存在的 runtime_group → 发布命中 0 台
    v_orphan = create_version(t_r2b["id"])
    admin.post(f"/api/v1/config-versions/{v_orphan['id']}/validate", headers=admin_h)
    pub_orphan = validate_publish(v_orphan["id"])
    record("orphan_scope_publish_affects_nothing(impact)",
           r.status_code == 200 and pub_orphan["affected_runtime_ids"] == [],
           {"template_scope": [d4.get("scope_type"), d4.get("scope_id")],
            "affected_runtime_ids": pub_orphan["affected_runtime_ids"], "runtime_id_in_scope": R2})

    # =====================================================================
    # 7. 删除守卫
    # =====================================================================
    r = admin.delete(f"/api/v1/config-templates/{t_referenced['id']}", headers=admin_h)
    det = err_details(r)
    vlist = det.get("versions", [])
    with factory() as db:
        from console.db.models import ConfigVersion
        rows3 = db.scalars(select(ConfigVersion).where(
            ConfigVersion.template_id == t_referenced["id"])).all()
        expect = sorted((x.id, x.version_no, x.status) for x in rows3)
    got = sorted((x["version_id"], x["version_no"], x["status"]) for x in vlist)
    still = admin.get(f"/api/v1/config-templates/{t_referenced['id']}")
    record("delete_in_use_409_accurate_and_template_kept",
           r.status_code == 409 and err_code(r) == "TEMPLATE_IN_USE"
           and det.get("versions_count") == len(expect) and got == expect
           and still.status_code == 200,
           {"status": r.status_code, "details": det, "db_versions": expect})

    # draft-only 版本也阻断删除
    t_draft = create_tpl(f"rv-draft-{uuid.uuid4().hex[:6]}")
    v_draft = create_version(t_draft["id"])
    r = admin.delete(f"/api/v1/config-templates/{t_draft['id']}", headers=admin_h)
    record("delete_with_draft_version_409", r.status_code == 409
           and err_code(r) == "TEMPLATE_IN_USE", [r.status_code, err_code(r)])

    # 未引用 → 204 + 空 body + GET 404 + 审计
    t_del = create_tpl(f"rv-del-{uuid.uuid4().hex[:6]}")
    r = admin.delete(f"/api/v1/config-templates/{t_del['id']}", headers=admin_h)
    gone = admin.get(f"/api/v1/config-templates/{t_del['id']}")
    aud_del = admin.get("/api/v1/audit-events",
                        params={"action": "config.template.delete", "page_size": 100}).json().get("items", [])
    mine_del = [x for x in aud_del if x["target_id"] == t_del["id"]]
    record("delete_unused_204_empty_body_get_404",
           r.status_code == 204 and (r.content in (b"", b"null")) and gone.status_code == 404,
           {"status": r.status_code, "body": r.text[:40], "get": gone.status_code})
    record("delete_audit_persisted",
           len(mine_del) == 1 and mine_del[0]["outcome"] == "success"
           and bool(mine_del[0].get("before_sha256")) and mine_del[0].get("after_sha256") is None,
           mine_del[:1])

    # =====================================================================
    # 7b. 附加边界（审计哈希如实 / 越权搬移 / 空 scope_id / 二次删除）
    # =====================================================================
    import hashlib

    from console.services.audit_service import content_hash

    def snap(d: dict) -> dict:
        canonical = json.dumps(d["body"], ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"))
        return {"name": d["name"], "scope_type": d["scope_type"], "scope_id": d["scope_id"],
                "body_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}

    t_hash = create_tpl(f"rv-hash-{uuid.uuid4().hex[:6]}")
    pre = admin.get(f"/api/v1/config-templates/{t_hash['id']}").json()["data"]
    nb = {"schema_version": "1.0", "runner": {"max_model_calls": 7}}
    r = admin.patch(f"/api/v1/config-templates/{t_hash['id']}",
                    json={"body": nb}, headers=admin_h)
    post = r.json()["data"] if r.status_code == 200 else {}
    rows_h = [x for x in admin.get("/api/v1/audit-events",
                                   params={"action": "config.template.update",
                                           "page_size": 100}).json().get("items", [])
              if x["target_id"] == t_hash["id"]]
    record("audit_hashes_equal_snapshot_content_hash",
           r.status_code == 200 and len(rows_h) == 1
           and rows_h[0]["before_sha256"] == content_hash(snap(pre))
           and rows_h[0]["after_sha256"] == content_hash(snap(post))
           and rows_h[0]["detail"]["changed_fields"] == ["body"],
           {"audit": rows_h[:1], "expect_before": content_hash(snap(pre)),
            "expect_after": content_hash(snap(post))})

    # scope_id-only 改到本组内 runtime（editor_group 有权）→ 200；改到组外 → 403
    t_g1b = create_tpl(f"rv-g1b-{uuid.uuid4().hex[:6]}", "runtime_group", G1)
    r1 = edgrp.patch(f"/api/v1/config-templates/{t_g1b['id']}",
                     json={"scope_type": "runtime", "scope_id": R1}, headers=edgrp_h)
    t_g1c = create_tpl(f"rv-g1c-{uuid.uuid4().hex[:6]}", "runtime_group", G1)
    r2 = edgrp.patch(f"/api/v1/config-templates/{t_g1c['id']}",
                     json={"scope_id": R3}, headers=edgrp_h)
    record("editor_group_narrow_to_runtime_in_group_200_and_reject_outside_403",
           r1.status_code == 200 and r2.status_code == 403,
           {"narrow_in_group": r1.status_code, "out_of_group": [r2.status_code, err_code(r2)]})

    r = admin.patch(f"/api/v1/config-templates/{t_g1c['id']}",
                    json={"scope_type": "runtime_group", "scope_id": ""}, headers=admin_h)
    record("patch_empty_scope_id_400", r.status_code == 400
           and err_code(r) == "INVALID_SCOPE", [r.status_code, err_code(r)])

    r = admin.delete(f"/api/v1/config-templates/{t_del['id']}", headers=admin_h)
    record("delete_again_404", r.status_code == 404, [r.status_code, err_code(r)])


    spec = app.openapi()
    paths = spec.get("paths", {})
    item = paths.get("/api/v1/config-templates/{template_id}", {})
    record("openapi_three_methods", set(item) >= {"get", "patch", "delete"} and len(paths) == 83,
           {"paths_count": len(paths), "methods": sorted(item)})
    record("openapi_delete_204", "204" in item.get("delete", {}).get("responses", {}),
           sorted(item.get("delete", {}).get("responses", {})))

    print(json.dumps({"total": len(RESULTS),
                      "failed": [r for r in RESULTS if r["result"] == "FAIL"],
                      "results": RESULTS}, ensure_ascii=False, indent=2))
    Path(__file__).with_name("probe_reviewer_def017.json").write_text(
        json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if all(r["result"] == "PASS" for r in RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
