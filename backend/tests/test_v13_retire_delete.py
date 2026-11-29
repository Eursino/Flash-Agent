"""v1.3 方案甲：配置版本退役 + 删除 + 模板删除，B3/B4 文案（t_b89ab7c1）。

证伪点（基线红 → 修复绿）：

**A1/A2 退役守卫（``POST /config-versions/{id}/retire``）**

1. 被 Runtime 的 ``desired`` / ``applied`` / **``last_good``** 引用 → ``409
   VERSION_RETIRE_PROTECTED`` + 逐条 blockers/guidance，版本一行没动、无退役审计；
2. 活跃灰度（pending/pilot_applied/expanding）的目标版本 → ``409`` 同上（``CANARY_ACTIVE``）；
3. 未进发布链（draft/validated）或已退役 → ``409 VERSION_STATE_INVALID``（不静默成功）。

**A3 方案甲口径**

4. 历史灰度（终态）保留审计流水但**不再锁死版本实体**：停止的灰度不再阻塞退役/删除，
   删除后灰度行仍在（``config_version_id`` 由外键 SET NULL 置空、``config_version_no``
   快照留痕），``GET /canary/{id}`` 仍可读；
5. 「已进入发布链不可删」解除：已停用（无引用）的已发布版本走「退役 → 删除」；
6. 退役/删除审计：``config.version.retire``（before=版本摘要 / after=NO_POST_VALUE）+
   ``config.version.delete`` 既有口径。

**A4 模板删除**：删尽版本后 ``DELETE /config-templates/{id}`` 解除 ``TEMPLATE_IN_USE``。

**B3/B4 文案**

7. ``publish`` 出参带 ``distribution_mode`` / ``affected_summary``：直发「影响 N 个
   Runtime」，灰度门控「待灰度批次下发」；分组发布 ``batch_publish`` 同源；
8. 超上限文案人性化为「384K（393216）」且保留精确整数。

**迁移 0018**：``fa_canary_releases.config_version_id`` 可空 + SET NULL，PG 往返可执行。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from console.db.base import begin_immediate
from console.db.models import AuditEvent, CanaryRelease, ConfigVersion, Runtime
from console.services import config_service
from console.services.audit_service import NO_POST_VALUE, content_hash
from shared.protocols.providers import humanize_token_limit
from tests.conftest import PG_ADMIN_URL, downgrade, upgrade
from tests.test_cfg008_canary_rollout import (
    advance,
    create_canary,
    make_group,
    make_template,
    publish,
    report_applied,
)
from tests.test_groups_canary import make_runtime


@pytest.fixture()
def app(settings):
    """关闭后台调度：本文件自己驱动状态变化，避免 tick 竞态造成 flake。"""
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def create_version(client, headers, template_id: str, body: dict, *, summary: str) -> str:
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": summary,
    }, headers=headers)
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


def retire(client, headers, version_id: str):
    return client.post(f"/api/v1/config-versions/{version_id}/retire", headers=headers)


def delete_version(client, headers, version_id: str):
    return client.delete(f"/api/v1/config-versions/{version_id}", headers=headers)


def audit_rows(app, target_id: str, action: str) -> list[AuditEvent]:
    with app.state.session_factory() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.target_id == target_id)
            .order_by(AuditEvent.created_at)
            .all()
        )


def reload_version(app, version_id: str) -> ConfigVersion | None:
    with app.state.session_factory() as db:
        return db.get(ConfigVersion, version_id)


def version_lifecycle(app, version_id: str) -> str:
    with app.state.session_factory() as db:
        return config_service.version_lifecycle(db.get(ConfigVersion, version_id))


def stopped_canary(client, headers, app, name: str) -> tuple[str, str, str, str]:
    """真实链路：v1 应用 → 发布 v2 → 建灰度（停止）→ 成员 desired/applied 回 v1。

    返回 ``(runtime_id, v1, v2, canary_id)``。停止后的灰度为**历史流水**（终态）。
    """
    runtime_id = make_runtime(app, f"{name}-solo")
    group_id = make_group(client, headers, f"{name}-group", [runtime_id])
    template_id, body = make_template(client, headers, f"{name}-tpl", max_model_calls=1)
    v1, _ = publish(client, headers, template_id, body, summary=f"{name}-v1")
    report_applied(app, runtime_id, v1)
    v2, _ = publish(client, headers, template_id,
                    {**body, "runner": {**body["runner"], "max_model_calls": 2}},
                    summary=f"{name}-v2")
    created = create_canary(client, headers, group_id, v2, runtime_id, key=f"{name}-create")
    assert created.status_code == 201, created.text
    canary_id = created.json()["data"]["id"]
    stopped = advance(client, headers, canary_id)
    assert stopped["status"] == "stopped", stopped

    # 灰度停止 ≠ 自动收口 desired：把设备切回 v1（真实 apply 链路），v2 才成为「已停用」。
    applied = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:apply",
        json={"config_version_id": v1}, headers={**headers, "Idempotency-Key": f"{name}-back-v1"},
    )
    assert applied.status_code == 202, applied.text
    report_applied(app, runtime_id, v1)
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.desired_version_id == v1, runtime.desired_version_id
        assert runtime.applied_version_id == v1, runtime.applied_version_id
    return runtime_id, v1, v2, canary_id


# ---------------------------------------------------------------------------
# A1/A2 —— 退役守卫（引用 / 活跃灰度 / 状态门槛）
# ---------------------------------------------------------------------------
def test_retire_blocked_when_runtime_desired_references_version(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "v13-desired-rt")
    template_id, body = make_template(client, admin_headers, "v13-desired-tpl", max_model_calls=1)
    version_id, affected = publish(client, admin_headers, template_id, body, summary="v13-desired")
    assert affected == [runtime_id]

    response = retire(client, admin_headers, version_id)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "VERSION_RETIRE_PROTECTED"
    blocker = next(b for b in error["details"]["blockers"] if b["code"] == "RUNTIME_REFERENCED")
    assert runtime_id in blocker["runtime_ids"]
    assert error["details"]["guidance"]
    # 零副作用：状态未变、没有退役审计
    assert version_lifecycle(app, version_id) == "published"
    assert audit_rows(app, version_id, "config.version.retire") == []


def test_retire_blocked_when_last_good_reference_remains(client, admin_headers):
    """**last_good 回滚锚点强保护**：desired 已前移，last_good 仍指向旧版本 → 不可退役。"""
    app = client.app
    runtime_id = make_runtime(app, "v13-lastgood-rt")
    template_id, body = make_template(client, admin_headers, "v13-lastgood-tpl", max_model_calls=1)
    v1, _ = publish(client, admin_headers, template_id, body, summary="v13-lastgood-v1")
    report_applied(app, runtime_id, v1)
    v2, _ = publish(client, admin_headers, template_id,
                    {**body, "runner": {**body["runner"], "max_model_calls": 2}},
                    summary="v13-lastgood-v2")
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.desired_version_id == v2
        assert runtime.last_good_version_id == v1, runtime.last_good_version_id

    response = retire(client, admin_headers, v1)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "VERSION_RETIRE_PROTECTED"
    blocker = next(b for b in error["details"]["blockers"] if b["code"] == "RUNTIME_REFERENCED")
    assert runtime_id in blocker["runtime_ids"]
    assert "last_good" in blocker["message"]
    assert version_lifecycle(app, v1) in {"published", "applied"}


def test_retire_blocked_by_active_canary(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "v13-active-solo")
    group_id = make_group(client, admin_headers, "v13-active-group", [runtime_id])
    template_id, body = make_template(client, admin_headers, "v13-active-tpl", max_model_calls=1)
    v1, _ = publish(client, admin_headers, template_id, body, summary="v13-active-v1")
    report_applied(app, runtime_id, v1)
    v2, _ = publish(client, admin_headers, template_id,
                    {**body, "runner": {**body["runner"], "max_model_calls": 2}},
                    summary="v13-active-v2")
    created = create_canary(client, admin_headers, group_id, v2, runtime_id, key="v13-active")
    assert created.status_code == 201, created.text

    response = retire(client, admin_headers, v2)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "VERSION_RETIRE_PROTECTED"
    codes = {b["code"] for b in error["details"]["blockers"]}
    assert "CANARY_ACTIVE" in codes
    assert version_lifecycle(app, v2) in {"published", "applied"}


@pytest.mark.parametrize("target", ["draft", "retired"])
def test_retire_requires_published_lifecycle(client, admin_headers, target):
    """草稿没有「退役」语义（直接删）；已退役重复退役 → 409，不静默成功。"""
    app = client.app
    template_id, body = make_template(client, admin_headers, f"v13-{target}-tpl", max_model_calls=1)
    version_id = create_version(client, admin_headers, template_id, body, summary=f"v13-{target}")
    if target == "retired":
        with app.state.session_factory() as db:
            begin_immediate(db)
            version = db.get(ConfigVersion, version_id)
            version.status = "retired"
            db.add(version)
            db.commit()

    response = retire(client, admin_headers, version_id)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "VERSION_STATE_INVALID"
    assert audit_rows(app, version_id, "config.version.retire") == []


def test_retire_requires_write_permission(client, viewer_headers, admin_headers):
    app = client.app
    template_id, body = make_template(client, admin_headers, "v13-rbac-tpl", max_model_calls=1)
    version_id, _ = publish(client, admin_headers, template_id, body, summary="v13-rbac")
    denied = retire(client, viewer_headers, version_id)
    assert denied.status_code == 403, denied.text
    assert version_lifecycle(app, version_id) == "published"
    assert audit_rows(app, version_id, "config.version.retire") == []


# ---------------------------------------------------------------------------
# A3 —— 历史灰度不再锁死；退役 → 删除全链路 + 审计
# ---------------------------------------------------------------------------
def test_stopped_canary_history_no_longer_blocks_retire_and_delete(client, admin_headers):
    app = client.app
    runtime_id, v1, v2, canary_id = stopped_canary(client, admin_headers, app, "v13-history")

    # 停止的灰度是终态历史流水：不再阻塞退役
    with app.state.session_factory() as db:
        expected_before = config_service.version_snapshot(db.get(ConfigVersion, v2))
        canary_before = db.get(CanaryRelease, canary_id)
        assert canary_before.status == "stopped"
        assert canary_before.config_version_id == v2
        assert canary_before.config_version_no == 2

    response = retire(client, admin_headers, v2)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "retired"
    assert version_lifecycle(app, v2) == "retired"

    rows = audit_rows(app, v2, "config.version.retire")
    assert len(rows) == 1 and rows[0].outcome == "success"
    # SEC-005：before = 退役前版本摘要，after = 显式「不再生效」快照
    assert rows[0].before_sha256 == content_hash(expected_before)
    assert rows[0].after_sha256 == content_hash(NO_POST_VALUE)

    # 退役后走既有 D10 删除入口物理删除（历史灰度流水不再 RESTRICT）
    deleted = delete_version(client, admin_headers, v2)
    assert deleted.status_code == 204, deleted.text
    assert reload_version(app, v2) is None
    delete_rows = audit_rows(app, v2, "config.version.delete")
    assert len(delete_rows) == 1 and delete_rows[0].outcome == "success"

    # 灰度流水仍在：版本引用被置空，版本号快照留下「当时灰度的是第几版」
    with app.state.session_factory() as db:
        canary = db.get(CanaryRelease, canary_id)
        assert canary is not None, "历史灰度流水必须保留（方案甲：保留审计痕迹）"
        assert canary.config_version_id is None
        assert canary.config_version_no == 2
    detail = client.get(f"/api/v1/canary/{canary_id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    payload = detail.json()["data"]
    assert payload["config_version_id"] is None
    assert payload["config_version_no"] == 2
    assert payload["status"] == "stopped"

    # v1 仍被 Runtime 引用 → 不可退役（守卫没有因为「能删历史灰度」而放松引用保护）
    still_referenced = retire(client, admin_headers, v1)
    assert still_referenced.status_code == 409, still_referenced.text
    assert still_referenced.json()["error"]["code"] == "VERSION_RETIRE_PROTECTED"


def test_published_version_never_used_retires_then_deletes_and_template_goes(
    client, admin_headers
):
    """「旧模板越积越多删不掉」的场景：已发布但从未下发过 → 退役 → 删除 → 模板可删。"""
    template_id, body = make_template(client, admin_headers, "v13-journey-tpl", max_model_calls=1)
    version_id, affected = publish(client, admin_headers, template_id, body, summary="v13-journey")
    assert affected == []  # 没有 Runtime 命中该模板范围 → 版本确实「已停用」

    # 直接删仍是受保护态（必须先退役，删除路径保持显式可审计）
    protected = delete_version(client, admin_headers, version_id)
    assert protected.status_code == 409, protected.text
    assert protected.json()["error"]["code"] == "VERSION_DELETE_PROTECTED"
    assert "retire" in protected.json()["error"]["details"]["guidance"][0]

    retired = retire(client, admin_headers, version_id)
    assert retired.status_code == 200, retired.text
    assert retired.json()["data"]["status"] == "retired"

    # 版本还在 → 模板仍被引用
    blocked = client.delete(f"/api/v1/config-templates/{template_id}", headers=admin_headers)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "TEMPLATE_IN_USE"

    assert delete_version(client, admin_headers, version_id).status_code == 204
    removed = client.delete(f"/api/v1/config-templates/{template_id}", headers=admin_headers)
    assert removed.status_code == 204, removed.text
    listed = client.get("/api/v1/config-templates", headers=admin_headers)
    assert listed.status_code == 200
    assert template_id not in {item["id"] for item in listed.json()["items"]}


# ---------------------------------------------------------------------------
# B3 —— 发布 affected 文案口径（直发 vs 灰度门控）
# ---------------------------------------------------------------------------
def test_publish_reports_direct_distribution(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "v13-b3-direct-rt")
    template_id, body = make_template(client, admin_headers, "v13-b3-direct-tpl", max_model_calls=1)
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": "b3-direct",
    }, headers=admin_headers)
    version_id = created.json()["data"]["id"]
    assert client.post(f"/api/v1/config-versions/{version_id}/validate",
                       headers=admin_headers).status_code == 200

    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert published.status_code == 200, published.text
    payload = published.json()["data"]
    assert payload["affected_runtime_ids"] == [runtime_id]
    assert payload["distribution_mode"] == "direct"
    assert payload["confirmed_runtime_count"] == 1
    assert payload["pending_runtime_count"] == 0
    assert "影响 1 个 Runtime" in payload["affected_summary"]
    assert "灰度" not in payload["affected_summary"]


def test_group_publish_during_canary_reports_pending_canary_delivery(client, admin_headers):
    """分组发布走灰度时：affected 文案区分「已确认下发」与「待灰度批次下发」。"""
    app = client.app
    ids = [make_runtime(app, f"v13-b3-canary-{index}") for index in range(2)]
    group_id = make_group(client, admin_headers, "v13-b3-canary-group", ids)
    template_id, body = make_template(client, admin_headers, "v13-b3-canary-tpl", max_model_calls=1)
    v1, _ = publish(client, admin_headers, template_id, body, summary="v13-b3-canary-v1")
    for runtime_id in ids:
        report_applied(app, runtime_id, v1)
    v2, _ = publish(client, admin_headers, template_id,
                    {**body, "runner": {**body["runner"], "max_model_calls": 2}},
                    summary="v13-b3-canary-v2")
    created = create_canary(client, admin_headers, group_id, v2, ids[0], key="v13-b3-canary")
    assert created.status_code == 201, created.text

    # 灰度的目标版本本身仍可分组下发（批次门控收敛，guard_publish_targets 放行）
    published = client.post(
        f"/api/v1/runtime-groups/{group_id}/publish",
        json={"config_version_id": v2, "require_ready": True},
        headers={**admin_headers, "Idempotency-Key": "v13-b3-group-publish"},
    )
    assert published.status_code == 200, published.text
    payload = published.json()["data"]
    assert payload["distribution_mode"] == "canary"
    # 只有试点（已确认批次）算「已下发」，其余成员待灰度推进
    assert payload["confirmed_runtime_count"] == 1
    assert payload["pending_runtime_count"] == 1
    assert "待灰度批次下发" in payload["affected_summary"]
    assert "影响 2 个 Runtime" not in payload["affected_summary"]


def test_group_publish_without_targets_says_nothing_delivered(client, admin_headers):
    """「影响 0 个 Runtime」不再出现：一台都没下发时给逐项原因的如实文案。"""
    app = client.app
    runtime_id = make_runtime(app, "v13-b3-zero-rt")
    group_id = make_group(client, admin_headers, "v13-b3-zero-group", [runtime_id])
    template_id, body = make_template(client, admin_headers, "v13-b3-zero-tpl", max_model_calls=1)
    version_id, _ = publish(client, admin_headers, template_id, body, summary="v13-b3-zero")
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        runtime.status = "revoked"
        db.add(runtime)
        db.commit()

    published = client.post(
        f"/api/v1/runtime-groups/{group_id}/publish",
        json={"config_version_id": version_id, "require_ready": True},
        headers={**admin_headers, "Idempotency-Key": "v13-b3-zero"},
    )
    assert published.status_code == 200, published.text
    payload = published.json()["data"]
    assert payload["summary"]["desired_set"] == 0
    assert "影响 0 个 Runtime" not in payload["affected_summary"]
    assert "未下发到任何 Runtime" in payload["affected_summary"]


# ---------------------------------------------------------------------------
# 审查 R1 MINOR-2/MINOR-4 修复的证伪（v1.3 BE-RETIRE-DELETE-FIX）
# ---------------------------------------------------------------------------
def test_cross_group_direct_publish_is_not_mislabelled_as_canary(client, admin_headers):
    """B 组直发 v2 时，A 组对 v2 的活跃灰度**不得**把 B 组标成「待灰度下发」（MINOR-4）。

    基线：``publish_delivery`` 按**版本**全局查活跃灰度 ⇒ B 组（1 台，非灰度成员）
    返回 ``mode='canary'`` / ``confirmed=0`` / ``pending=1`` /「待灰度批次下发」——
    但 B 组的 desired 本事务里已经置好、不受 A 组批次门控。修复后按目标 Runtime 逐台
    判定：B 组无灰度成员 ⇒ ``mode='direct'`` /「影响 1 个 Runtime」。
    """
    app = client.app
    a_runtime = make_runtime(app, "v13-m4-a")
    b_runtime = make_runtime(app, "v13-m4-b")
    group_a = make_group(client, admin_headers, "v13-m4-group-a", [a_runtime])
    group_b = make_group(client, admin_headers, "v13-m4-group-b", [b_runtime])
    template_id, body = make_template(client, admin_headers, "v13-m4-tpl", max_model_calls=1)
    v1, _ = publish(client, admin_headers, template_id, body, summary="v13-m4-v1")
    for runtime_id in (a_runtime, b_runtime):
        report_applied(app, runtime_id, v1)
    v2, _ = publish(
        client, admin_headers, template_id,
        {**body, "runner": {**body["runner"], "max_model_calls": 2}},
        summary="v13-m4-v2",
    )
    canary = create_canary(client, admin_headers, group_a, v2, a_runtime, key="v13-m4-canary")
    assert canary.status_code == 201, canary.text

    published = client.post(
        f"/api/v1/runtime-groups/{group_b}/publish",
        json={"config_version_id": v2, "require_ready": True},
        headers={**admin_headers, "Idempotency-Key": "v13-m4-group-b"},
    )
    assert published.status_code == 200, published.text
    payload = published.json()["data"]
    print("PROBE M4", {
        "desired_set": payload["summary"]["desired_set"],
        "mode": payload["distribution_mode"],
        "confirmed": payload["confirmed_runtime_count"],
        "pending": payload["pending_runtime_count"],
        "summary": payload["affected_summary"],
    })
    assert payload["summary"]["desired_set"] == 1
    assert payload["distribution_mode"] == "direct", payload["affected_summary"]
    assert payload["confirmed_runtime_count"] == 1
    assert payload["pending_runtime_count"] == 0
    assert "影响 1 个 Runtime" in payload["affected_summary"]
    assert "灰度" not in payload["affected_summary"]


def test_template_in_use_points_to_retire_then_delete_path(client, admin_headers):
    """``TEMPLATE_IN_USE`` 文案指向「退役 → 删除 → 删模板」（MINOR-2）。

    基线文案「版本是配置审计链，不允许删除；如需停用请改用其他模板并停止发布」在方案甲下
    已不成立（存在可退役→删除的路径），会把人挡在错误方向。
    """
    app = client.app
    make_runtime(app, "v13-m2-rt")
    template_id, body = make_template(client, admin_headers, "v13-m2-tpl", max_model_calls=1)
    publish(client, admin_headers, template_id, body, summary="v13-m2-v1")

    blocked = client.delete(f"/api/v1/config-templates/{template_id}", headers=admin_headers)
    assert blocked.status_code == 409, blocked.text
    error = blocked.json()["error"]
    message = error["message"]
    guidance = error["details"].get("guidance", "")
    print("PROBE M2", {"message": message, "guidance": guidance})
    assert error["code"] == "TEMPLATE_IN_USE"
    assert "退役" in message and "retire" in message, message
    assert "不允许删除" not in message, message
    assert "改用其他模板" not in message, message
    assert "退役" in guidance and "retire" in guidance, guidance
    assert error["details"]["versions"], error["details"]


def test_delete_version_contract_describes_plan_a_history_canary(client):
    """``DELETE /config-versions/{id}`` 的契约描述与方案甲一致（MINOR-1）。

    基线：docstring（⇒ OpenAPI description，⇒ 两份契约副本）仍写「被任何灰度流水引用的
    版本」受保护 —— 与实现（历史终态灰度不再阻塞，``ON DELETE SET NULL`` 留痕）漂移。
    """
    from pathlib import Path

    path = "/api/v1/config-versions/{version_id}"
    live = client.app.openapi()["paths"][path]["delete"]["description"]
    repo_copy_path = Path(__file__).resolve().parents[1] / "docs/contracts/openapi.json"
    repo_copy = json.loads(repo_copy_path.read_text(encoding="utf-8"))
    repo_desc = repo_copy["paths"][path]["delete"]["description"]
    project_copy = Path("/opt/data/projects/flash-agent/docs/contracts/openapi.json")
    project_desc = (
        json.loads(project_copy.read_text(encoding="utf-8"))["paths"][path]["delete"]["description"]
        if project_copy.exists()
        else live
    )
    print("PROBE M1", {
        "live_mentions_any_history": "被任何灰度流水引用" in live,
        "live_mentions_plan_a": "方案甲" in live,
    })
    for desc in (live, repo_desc, project_desc):
        assert "被任何灰度流水引用" not in desc, desc
        assert "方案甲" in desc, desc
        assert "ON DELETE SET NULL" in desc, desc
        assert "retire" in desc, desc


# ---------------------------------------------------------------------------
# B4 —— 超上限文案人性化（保留精确整数）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (393216, "384K（393216）"),
        (1048576, "1M（1048576）"),
        (131072, "128K（131072）"),
        (1536, "1536"),
        (512, "512"),
    ],
)
def test_humanize_token_limit_keeps_exact_integer(value, expected):
    assert humanize_token_limit(value) == expected
    assert str(value) in expected


def test_over_ceiling_message_is_humanized_in_config_schema():
    outcome = config_service.validate_config_body({"provider": {"max_tokens": "384.5K"}}, partial=True)
    assert outcome.valid is False
    text = " | ".join(outcome.errors)
    assert "393728" in text and "393216" in text, outcome.errors
    assert "384K（393216）" in text, outcome.errors
    assert "is greater than the maximum" not in text


def test_over_ceiling_message_is_humanized_in_provider_options(client, admin_headers):
    body = {
        "name": "v13-b4-overflow",
        "base_url": "https://api.example.com/v1",
        "model_id": "gpt-test",
        "provider_kind": "openai_compatible",
        "options": {"max_tokens": 393217},
    }
    rejected = client.post("/api/v1/provider-presets", json=body, headers=admin_headers)
    assert rejected.status_code == 400, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "INVALID_PROVIDER_OPTION"
    assert "393216" in error["message"], error["message"]
    assert "384K（393216）" in error["message"], error["message"]


# ---------------------------------------------------------------------------
# 迁移 0018：灰度版本引用 SET NULL + 版本号快照（真实 PG 往返）
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_pg_migration_0018_canary_reference_snapshot(db_url: str) -> None:
    if not PG_ADMIN_URL:
        pytest.skip("FA_TEST_PG_URL 未设置")
    upgrade(db_url, "head")
    engine = create_engine(db_url)
    now = "2026-01-01T00:00:00Z"
    try:
        with engine.begin() as connection:
            columns = connection.execute(
                text(
                    "SELECT column_name, is_nullable FROM information_schema.columns"
                    " WHERE table_schema = current_schema()"
                    " AND table_name = 'fa_canary_releases'"
                    " AND column_name IN ('config_version_id','config_version_no')"
                )
            ).all()
            nullable = {name: is_nullable for name, is_nullable in columns}
            assert nullable == {"config_version_id": "YES", "config_version_no": "YES"}, nullable
            on_delete = connection.execute(
                text(
                    "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c"
                    " WHERE c.conrelid = to_regclass('fa_canary_releases')"
                    " AND c.contype = 'f'"
                    " AND pg_get_constraintdef(c.oid) LIKE '%config_version_id%'"
                )
            ).scalars().all()
            assert on_delete and "ON DELETE SET NULL" in on_delete[0], on_delete

            # 真实 SET NULL 语义：建组/版本/灰度 → 删版本 → 灰度行仍在、引用置空、快照留存
            connection.execute(text(
                "INSERT INTO fa_runtime_groups (id, name, created_at)"
                " VALUES ('g-1','g-1',:now)"
            ), {"now": now})
            connection.execute(text(
                "INSERT INTO fa_config_templates (id, name, scope_type, scope_id, schema_version,"
                " body_json, created_by, created_at, updated_at)"
                " VALUES ('tpl-1','tpl-1','global','','1.0','{}'::jsonb,NULL,:now,:now)"
            ), {"now": now})
            connection.execute(text(
                "INSERT INTO fa_config_versions (id, template_id, version_no, status,"
                " schema_version, body_json, body_sha256, change_summary, apply_status, created_at)"
                " VALUES ('v-1','tpl-1',7,'published','1.0','{}'::jsonb,'sha','','',:now)"
            ), {"now": now})
            connection.execute(text(
                "INSERT INTO fa_canary_releases (id, group_id, config_version_id,"
                " config_version_no, status, phase, members_json, results_json,"
                " created_at, updated_at)"
                " VALUES ('c-1','g-1','v-1',7,'stopped','pilot','[]'::jsonb,"
                " '{}'::jsonb,:now,:now)"
            ), {"now": now})
            connection.execute(text("DELETE FROM fa_config_versions WHERE id = 'v-1'"))
        with engine.connect() as connection:
            row = connection.execute(text(
                "SELECT config_version_id, config_version_no FROM fa_canary_releases"
                " WHERE id = 'c-1'"
            )).one()
            assert row[0] is None
            assert row[1] == 7

        # 降级：孤儿流水被显式丢弃（无法还原外键），列回到 NOT NULL + RESTRICT
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM fa_canary_releases WHERE id = 'c-1'"))
        downgrade(db_url, "0017_operation_type_provision")
        with engine.connect() as connection:
            columns = connection.execute(
                text(
                    "SELECT column_name, is_nullable FROM information_schema.columns"
                    " WHERE table_schema = current_schema()"
                    " AND table_name = 'fa_canary_releases'"
                    " AND column_name IN ('config_version_id','config_version_no')"
                )
            ).all()
            assert {name for name, _ in columns} == {"config_version_id"}
            assert columns[0][1] == "NO"
        upgrade(db_url, "head")
    finally:
        engine.dispose()
