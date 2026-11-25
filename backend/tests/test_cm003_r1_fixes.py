"""CM-003 R1 审查修复的效果级回归（MAJOR-1 + 安全 MINOR + 影响面 MINOR）。

审查报告：``docs/code_review_report_cm003_r1.md``（approved=false，1 MAJOR / 9 MINOR）。
本文件只固化**行为效果**，每项都是「造出会出错的现场 → 断言修复后的真实结果」：

- MAJOR-1：``model`` 筛选与回显同口径 —— 造 applied≠desired 的漂移机器，断言单值命中唯一、
  回显与筛选值一致、筛选下拉的每个模型值都能筛到「回显该值」的机器；
- m1：标签审计的可读明细（added/removed）真正落库；
- m3：库内大小写重复行时 ``PUT []``/单删能清干净；
- m4：标签字符集白名单（``/``、``,``、``<script>`` 等写不进去，也就不会成为存储型 XSS 素材）；
- m5：无 ``nodes:read`` 的主体不得经 ``/runtime-filter-options`` 读到 Node 名称；
- m6：``status`` / ``tag`` 筛选在执行计划里真的走索引（``SCAN fa_runtimes`` 消失）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from console.db.base import begin_immediate
from console.db.models import AuditEvent, Runtime, RuntimeTag, Role, User, UserRole
from console.security.passwords import hash_password
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.roles import RoleCode
from tests.conftest import ADMIN_PASSWORD, ORIGIN, VIEWER_PASSWORD, auth_headers, login

TESTER_PASSWORD = "TesterPassw0rd!2026"


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def body_with_model(model: str) -> str:
    body = default_runtime_config()
    body["provider"]["model"] = model
    return json.dumps(body, ensure_ascii=False)


def get(client: TestClient, path: str, headers: dict[str, str]) -> dict:
    response = client.get(path, headers=headers)
    assert response.status_code == 200, f"{path} -> {response.status_code} {response.text[:400]}"
    return response.json()


def create_runtime(client: TestClient, headers: dict[str, str], name: str) -> str:
    response = client.post("/api/v1/runtimes", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def publish_model_version(app, name: str, model: str) -> str:
    """建一个已发布的配置版本，``body.provider.model = model``。"""
    from console.services import config_service

    body = default_runtime_config()
    body["provider"]["model"] = model
    with app.state.session_factory() as db:
        begin_immediate(db)
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="cm003 r1 dataset",
            created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def set_runtime_state(app, runtime_id: str, **fields) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        for key, value in fields.items():
            setattr(runtime, key, value)
        runtime.updated_at = now()
        db.add(runtime)
        db.commit()


def physical_delete(app, runtime_ids: list[str]) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.query(Runtime).filter(Runtime.id.in_(runtime_ids)).delete(synchronize_session=False)
        db.commit()


# ---------------------------------------------------------------------------
# MAJOR-1：model 维度筛选/展示同源
# ---------------------------------------------------------------------------
def test_model_filter_and_display_share_one_scope(client, admin_headers, app) -> None:
    """漂移机器（applied=m-large / desired=m-small）只能命中一个 model，且回显一致。"""
    desired_model, applied_model = "r1-desired-model", "r1-applied-model"
    desired_version_id = publish_model_version(app, "r1-drift-version", desired_model)

    drift_id = create_runtime(client, admin_headers, "r1-drift-machine")
    desired_only_id = create_runtime(client, admin_headers, "r1-desired-only")
    trimmed_id = create_runtime(client, admin_headers, "r1-trimmed-machine")

    # 真实漂移现场：新版本已下发（desired）但设备仍跑旧模型（applied）。
    set_runtime_state(
        app, drift_id,
        applied_config_json=body_with_model(applied_model),
        desired_version_id=desired_version_id,
    )
    # 期望版本兜底：设备没上报过 applied 配置。
    set_runtime_state(app, desired_only_id, applied_config_json=None,
                      desired_version_id=desired_version_id)
    # trim 口径：applied 里带空白，展示侧 strip、筛选侧也要 trim 后才相等。
    set_runtime_state(app, trimmed_id, applied_config_json=body_with_model(f"  {applied_model}-2  "))

    base = "/api/v1/runtimes?page_size=100"
    try:
        # 1) 漂移机器只命中 applied 值（回显值），不再同时命中 desired 值。
        applied_page = get(client, f"{base}&keyword=r1-drift&model={applied_model}", admin_headers)
        assert applied_page["total"] == 1, applied_page["total"]
        assert [row["name"] for row in applied_page["items"]] == ["r1-drift-machine"]
        assert applied_page["items"][0]["model"] == applied_model

        drifted_out = get(
            client, f"{base}&keyword=r1-drift&model={desired_model}", admin_headers
        )
        assert drifted_out["total"] == 0, "MAJOR-1：漂移机器不应再命中 desired 模型"
        assert drifted_out["items"] == []

        # 2) 没上报 applied 的机器仍按期望版本兜底命中，且回显一致。
        fallback = get(
            client, f"{base}&keyword=r1-desired-only&model={desired_model}", admin_headers
        )
        assert fallback["total"] == 1
        assert fallback["items"][0]["model"] == desired_model

        # 3) trim 口径一致：带空白的 applied 值仍能按「去空白后」的值筛到。
        trimmed = get(
            client, f"{base}&keyword=r1-trimmed&model={applied_model}-2", admin_headers
        )
        assert trimmed["total"] == 1
        assert trimmed["items"][0]["model"] == f"{applied_model}-2"

        # 4) 不变量：下拉里的每个模型值都能筛到「回显该值」的机器；反之每台机器的回显值
        #    都能在筛选中命中自己（一台机器只属于一个 model）。
        options = get(client, "/api/v1/runtime-filter-options", admin_headers)["data"]
        for option in options["models"]:
            page = get(client, f"{base}&model={option}", admin_headers)
            assert page["total"] >= 1, f"下拉里有 {option} 却筛不出任何机器"
            for row in page["items"]:
                assert (row["model"] or "").lower() == option.lower(), option

        mine = get(client, f"{base}&keyword=r1-", admin_headers)
        assert mine["total"] == 3
        for row in mine["items"]:
            assert row["model"] is not None
            hit = get(client, f"{base}&model={row['model']}", admin_headers)
            assert row["id"] in {item["id"] for item in hit["items"]}, row["name"]
    finally:
        physical_delete(app, [drift_id, desired_only_id, trimmed_id])


# ---------------------------------------------------------------------------
# m1：标签审计的可读明细
# ---------------------------------------------------------------------------
def test_tag_audit_detail_carries_added_removed(client, admin_headers, app) -> None:
    runtime_id = create_runtime(client, admin_headers, "r1-audit-tags")
    tags_url = f"/api/v1/runtimes/{runtime_id}/tags"
    try:
        first = client.put(tags_url, json={"tags": ["audit-a"]}, headers=admin_headers)
        assert first.status_code == 200, first.text
        second = client.put(
            tags_url, json={"tags": ["audit-a", "audit-b"]}, headers=admin_headers
        )
        assert second.status_code == 200, second.text
        third = client.put(tags_url, json={"tags": ["audit-b"]}, headers=admin_headers)
        assert third.status_code == 200, third.text

        with app.state.session_factory() as db:
            rows = (
                db.query(AuditEvent)
                .filter(
                    AuditEvent.action == "runtime.tags.update",
                    AuditEvent.target_id == runtime_id,
                )
                .order_by(AuditEvent.created_at, AuditEvent.id)
                .all()
            )
        assert len(rows) == 3
        details = [json.loads(row.detail_json) for row in rows]
        # 可读事实必须落 detail（哈希不可逆，不能只靠 before/after sha256）。
        assert details[0] == {"added": ["audit-a"], "removed": [], "tags_after": ["audit-a"]}
        assert details[1] == {"added": ["audit-b"], "removed": [], "tags_after": ["audit-a", "audit-b"]}
        assert details[2] == {"added": [], "removed": ["audit-a"], "tags_after": ["audit-b"]}
        # SEC-005 口径不回退：每条仍有非空且互不相同的 before/after 哈希。
        assert len({row.before_sha256 for row in rows}) == 3
        assert all(row.after_sha256 for row in rows)
        assert {row.before_sha256 for row in rows} & {row.after_sha256 for row in rows} == set()
    finally:
        physical_delete(app, [runtime_id])


# ---------------------------------------------------------------------------
# m3：大小写重复行下的清空/单删
# ---------------------------------------------------------------------------
def _insert_raw_tag(app, runtime_id: str, tag: str) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(
            RuntimeTag(
                id=str(uuid.uuid4()), runtime_id=runtime_id, tag=tag,
                created_by=None, created_at=now(),
            )
        )
        db.commit()


def _stored_tags(app, runtime_id: str) -> list[str]:
    with app.state.session_factory() as db:
        return sorted(
            row.tag for row in db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id)
        )


def test_case_duplicate_tags_can_be_cleared_and_deleted(client, admin_headers, app) -> None:
    runtime_id = create_runtime(client, admin_headers, "r1-dupe-tags")
    tags_url = f"/api/v1/runtimes/{runtime_id}/tags"
    try:
        # 脏数据现场：直连写库留下大小写重复行（API 正常路径不可达）。
        _insert_raw_tag(app, runtime_id, "prod")
        _insert_raw_tag(app, runtime_id, "Prod")
        assert _stored_tags(app, runtime_id) == ["Prod", "prod"]

        # PUT [] 必须真的清空（旧实现返回 200 但仍剩一行）。
        cleared = client.put(tags_url, json={"tags": []}, headers=admin_headers)
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["data"]["tags"] == []
        assert _stored_tags(app, runtime_id) == []

        # 覆盖写只保留一行（每个逻辑标签一行），不是两行镜像。
        _insert_raw_tag(app, runtime_id, "prod")
        _insert_raw_tag(app, runtime_id, "Prod")
        replaced = client.put(tags_url, json={"tags": ["prod"]}, headers=admin_headers)
        assert replaced.json()["data"]["tags"] == ["prod"]
        assert _stored_tags(app, runtime_id) == ["prod"]

        # 单标签删除同样整组删除（旧实现只删一行，读回还有）。
        _insert_raw_tag(app, runtime_id, "Prod")
        assert _stored_tags(app, runtime_id) == ["Prod", "prod"]
        deleted = client.delete(f"{tags_url}/PROD", headers=admin_headers)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"]["tags"] == []
        assert _stored_tags(app, runtime_id) == []
    finally:
        physical_delete(app, [runtime_id])


# ---------------------------------------------------------------------------
# m4：标签字符集白名单（存储型 XSS / 不可寻址标签）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_tag",
    ["a/b", "x,y", "<script>alert(1)</script>", "a'b", 'a"b', "a\\b", "a<b>"],
)
def test_tag_charset_whitelist_rejects_unsafe_tags(client, admin_headers, app, bad_tag: str) -> None:
    runtime_id = create_runtime(client, admin_headers, f"r1-badtag-{uuid.uuid4().hex[:8]}")
    tags_url = f"/api/v1/runtimes/{runtime_id}/tags"
    try:
        rejected = client.put(tags_url, json={"tags": [bad_tag]}, headers=admin_headers)
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["error"]["code"] == "INVALID_TAG"
        with app.state.session_factory() as db:
            assert (
                db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id).count() == 0
            ), "非法标签不得入库"
        # 筛选参数同一口径：非法标签不可能存在，直接 400 而不是静默 0 行。
        # （``,`` 例外：``?tag=`` 先把逗号当多值分隔符拆开，两个片段各自合法 → 命中 0 行。）
        filtered = client.get("/api/v1/runtimes", params={"tag": bad_tag}, headers=admin_headers)
        if "," in bad_tag:
            assert filtered.status_code == 200, filtered.text
            assert filtered.json()["total"] == 0
        else:
            assert filtered.status_code == 400, filtered.text
    finally:
        physical_delete(app, [runtime_id])


def test_tag_charset_whitelist_accepts_normal_tags(client, admin_headers, app) -> None:
    runtime_id = create_runtime(client, admin_headers, "r1-goodtag")
    tags_url = f"/api/v1/runtimes/{runtime_id}/tags"
    try:
        wanted = ["Blue", "ops team", "标签-1", "a.b:c+1", "v1.2.3"]
        put = client.put(tags_url, json={"tags": wanted}, headers=admin_headers)
        assert put.status_code == 200, put.text
        assert put.json()["data"]["tags"] == sorted(wanted, key=str.lower)
        # 换行/制表符被压成空格（控制字符不入库），仍属合法标签。
        collapsed = client.put(tags_url, json={"tags": ["a\nb\tc"]}, headers=admin_headers)
        assert collapsed.status_code == 200, collapsed.text
        assert collapsed.json()["data"]["tags"] == ["a b c"]
        # 可寻址：能按标签筛到、能单独删除。
        assert get(client, "/api/v1/runtimes?tag=Blue&page_size=100", admin_headers)["total"] == 0
        client.put(tags_url, json={"tags": wanted}, headers=admin_headers)
        filtered = get(client, "/api/v1/runtimes?tag=Blue&page_size=100", admin_headers)
        assert [row["id"] for row in filtered["items"]] == [runtime_id]
        deleted = client.delete(f"{tags_url}/{wanted[0]}", headers=admin_headers)
        assert deleted.status_code == 200, deleted.text
        assert wanted[0] not in deleted.json()["data"]["tags"]
    finally:
        physical_delete(app, [runtime_id])


# ---------------------------------------------------------------------------
# m5：/runtime-filter-options 的 Node 名称需要 nodes:read
# ---------------------------------------------------------------------------
@pytest.fixture()
def tester_headers(client, app) -> dict[str, str]:
    """只有 ``runtimes:read``（无 ``nodes:read``）的主体：TESTER 角色。

    注意：登录会覆盖 ``client`` 的会话 Cookie，因此需要 admin 的用例应在使用本 fixture
    之后重新登录 admin（见 ``test_filter_options_nodes_require_nodes_read`` 的做法）。
    """
    _seed_tester(app)
    return auth_headers(login(client, "tester_r1", TESTER_PASSWORD))


def _seed_tester(app) -> None:
    """建 TESTER 角色用户（只用于需要「无 nodes:read」主体的用例）。"""
    with app.state.session_factory() as db:
        begin_immediate(db)
        role = db.scalar(select(Role).where(Role.code == RoleCode.TESTER.value))
        assert role is not None
        user = User(
            id="tester-r1", username="tester_r1", display_name="测试人员",
            password_hash=hash_password(TESTER_PASSWORD), status="active",
            created_at=now(), updated_at=now(),
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id, scope_type="global", scope_id=""))
        db.commit()


def test_filter_options_nodes_require_nodes_read(client, admin_headers, app) -> None:
    """无 ``nodes:read`` 的主体不得经筛选下拉读到 Node 名称（R1 审查 MINOR m5）。"""
    node = client.post(
        "/api/v1/nodes", json={"name": "r1-secret-node", "host_label": "r1"}, headers=admin_headers
    )
    assert node.status_code == 201, node.text
    node_id = node.json()["data"]["id"]
    runtime_id = create_runtime(client, admin_headers, "r1-node-scope")
    set_runtime_state(app, runtime_id, node_id=node_id)
    try:
        # 有 nodes:read 的主体（admin）能看到 Node 名称。
        admin_options = get(client, "/api/v1/runtime-filter-options", admin_headers)["data"]
        assert {"id": node_id, "name": "r1-secret-node"} in admin_options["nodes"]

        # 切到 TESTER（只有 runtimes:read）：登录会覆盖 Cookie/CSRF，后续按新主体断言。
        _seed_tester(app)
        tester_headers = auth_headers(login(client, "tester_r1", TESTER_PASSWORD))
        assert client.get("/api/v1/nodes", headers=tester_headers).status_code == 403
        options = get(client, "/api/v1/runtime-filter-options", headers=tester_headers)["data"]
        assert options["nodes"] == [], options["nodes"]
        # 其余下拉不受影响（TESTER 有 runtimes:read）。
        listing = get(client, "/api/v1/runtimes?page_size=100", headers=tester_headers)
        assert "r1-node-scope" in {row["name"] for row in listing["items"]}
        assert options["models"] is not None and options["statuses"]
    finally:
        # 登录主体已切回 admin 才能做清理（node 无删除端点，物理清行）。
        admin_headers = auth_headers(login(client, "admin", ADMIN_PASSWORD))
        physical_delete(app, [runtime_id])
        with app.state.session_factory() as db:
            from console.db.models import Node

            begin_immediate(db)
            db.query(Node).filter(Node.id == node_id).delete(synchronize_session=False)
            db.commit()
        assert client.get("/api/v1/nodes", headers=admin_headers).status_code == 200


# ---------------------------------------------------------------------------
# m6：status / tag 筛选真的走索引
# ---------------------------------------------------------------------------
def _capture_sql(app, action):
    captured: list[tuple[str, object]] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        captured.append((statement, parameters))

    engine = app.state.engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        action()
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    return captured


def _query_plan(app, statement: str, parameters) -> str:
    params = parameters if parameters is not None else ()
    with sqlite3.connect(app.state.engine.url.database) as raw:
        # ANALYZE 让计划基于真实统计（与生产规模接近），避免空库上的估算偏差。
        raw.execute("ANALYZE")
        rows = raw.execute("EXPLAIN QUERY PLAN " + statement, params).fetchall()
    return "\n".join(str(row) for row in rows)


@pytest.mark.sqlite_only  # 直接 sqlite3 连接库文件做 EXPLAIN QUERY PLAN（索引计划是 SQLite 语义；
# PG 侧索引存在性由 test_pg_matrix 的迁移断言覆盖）
def test_status_and_tag_filters_use_indexes(client, admin_headers, app) -> None:
    runtime_ids = [create_runtime(client, admin_headers, f"r1-idx-{i}") for i in range(5)]
    runtime_id = runtime_ids[0]
    assert client.put(
        f"/api/v1/runtimes/{runtime_id}/tags", json={"tags": ["idx-prod"]}, headers=admin_headers
    ).status_code == 200
    set_runtime_state(app, runtime_id, status="online")
    try:
        tag_sql = _capture_sql(
            app, lambda: get(client, "/api/v1/runtimes?tag=idx-prod&page_size=100", admin_headers)
        )
        tag_statements = [
            (sql, params) for sql, params in tag_sql if "fa_runtime_tags" in sql.lower()
        ]
        assert tag_statements, "标签筛选没有产生 tag 表查询"
        tag_plans = [_query_plan(app, sql, params) for sql, params in tag_statements]
        plan_text = "\n".join(tag_plans)
        assert "idx_runtime_tags_tag_lower" in plan_text, plan_text
        assert "SCAN fa_runtime_tags" not in plan_text, plan_text

        status_sql = _capture_sql(
            app, lambda: get(client, "/api/v1/runtimes?status=online&page_size=100", admin_headers)
        )
        status_statements = [
            (sql, params)
            for sql, params in status_sql
            if "from fa_runtimes" in sql.lower() and "status" in sql.lower()
        ]
        assert status_statements, "状态筛选没有产生 runtimes 表查询"
        status_plan = "\n".join(
            _query_plan(app, sql, params) for sql, params in status_statements
        )
        assert "idx_runtime_status" in status_plan, status_plan
    finally:
        physical_delete(app, runtime_ids)
